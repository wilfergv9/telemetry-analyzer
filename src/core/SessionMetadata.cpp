#include "core/SessionMetadata.hpp"

#include "core/MemoryMonitor.hpp"

#include <cmath>
#include <fstream>
#include <iomanip>
#include <locale>
#include <ostream>
#include <sstream>
#include <string_view>
#include <sys/utsname.h>
#include <system_error>

namespace {

std::string_view trimView(std::string_view text) {
    const auto first = text.find_first_not_of(" \t\r\n");
    if (first == std::string_view::npos) {
        return {};
    }
    const auto last = text.find_last_not_of(" \t\r\n");
    return text.substr(first, last - first + 1);
}

std::string unquoteOsReleaseValue(std::string_view raw) {
    raw = trimView(raw);
    if (raw.size() >= 2 &&
        ((raw.front() == '"' && raw.back() == '"') ||
         (raw.front() == '\'' && raw.back() == '\''))) {
        const char quote = raw.front();
        raw = raw.substr(1, raw.size() - 2);
        if (quote == '\'') {
            return std::string(raw);
        }

        std::string unescaped;
        unescaped.reserve(raw.size());
        for (std::size_t i = 0; i < raw.size(); ++i) {
            if (raw[i] == '\\' && i + 1 < raw.size()) {
                ++i;
            }
            unescaped.push_back(raw[i]);
        }
        return unescaped;
    }
    return std::string(raw);
}

std::optional<std::string> readCpuModel() {
    std::ifstream file("/proc/cpuinfo");
    if (!file.is_open()) {
        return std::nullopt;
    }

    std::string line;
    while (std::getline(file, line)) {
        const auto colon = line.find(':');
        if (colon == std::string::npos) {
            continue;
        }
        const auto key = trimView(std::string_view(line).substr(0, colon));
        if (key == "model name") {
            const auto value = trimView(std::string_view(line).substr(colon + 1));
            if (!value.empty()) {
                return std::string(value);
            }
        }
    }
    return std::nullopt;
}

std::optional<std::string> readKernelRelease() {
    struct utsname uts{};
    if (uname(&uts) == 0 && uts.release[0] != '\0') {
        return std::string(uts.release);
    }
    return std::nullopt;
}

std::optional<std::string> readDistroName() {
    std::ifstream file("/etc/os-release");
    if (!file.is_open()) {
        return std::nullopt;
    }

    std::optional<std::string> prettyName;
    std::optional<std::string> fallbackName;

    std::string line;
    while (std::getline(file, line)) {
        const auto trimmed = trimView(line);
        if (trimmed.empty() || trimmed.front() == '#') {
            continue;
        }
        const auto eq = trimmed.find('=');
        if (eq == std::string_view::npos) {
            continue;
        }
        const auto key = trimView(trimmed.substr(0, eq));
        const std::string value = unquoteOsReleaseValue(trimmed.substr(eq + 1));
        if (value.empty()) {
            continue;
        }

        if (key == "PRETTY_NAME") {
            prettyName = value;
            break;
        }
        if (key == "NAME") {
            fallbackName = value;
        }
    }

    return prettyName ? prettyName : fallbackName;
}

void writeJsonString(std::ostream& out, std::string_view text) {
    out << '"';
    for (unsigned char ch : text) {
        switch (ch) {
            case '"':  out << "\\\""; break;
            case '\\': out << "\\\\"; break;
            case '\b': out << "\\b";  break;
            case '\f': out << "\\f";  break;
            case '\n': out << "\\n";  break;
            case '\r': out << "\\r";  break;
            case '\t': out << "\\t";  break;
            default:
                if (ch < 0x20) {
                    out << "\\u00"
                        << std::hex << std::nouppercase << std::setw(2) << std::setfill('0')
                        << static_cast<int>(ch)
                        << std::dec;
                } else {
                    out << static_cast<char>(ch);
                }
                break;
        }
    }
    out << '"';
}

void writeOptionalString(std::ostream& out, const std::optional<std::string>& value) {
    if (!value) {
        out << "null";
        return;
    }
    writeJsonString(out, *value);
}

template <typename IntType>
void writeOptionalInt(std::ostream& out, const std::optional<IntType>& value) {
    if (!value) {
        out << "null";
        return;
    }
    out << *value;
}

void writeJsonDouble(std::ostream& out, double value, int precision) {
    if (!std::isfinite(value)) {
        out << "null";
        return;
    }
    std::ostringstream oss;
    oss.imbue(std::locale::classic());
    oss << std::fixed << std::setprecision(precision) << value;
    out << oss.str();
}

void writeOptionalDouble(std::ostream& out, const std::optional<double>& value, int precision) {
    if (!value) {
        out << "null";
        return;
    }
    writeJsonDouble(out, *value, precision);
}

}  // namespace

SystemInfo SessionMetadata::collectSystemInfo() {
    SystemInfo info;
    info.cpuModel = readCpuModel();

    MemoryMonitor memoryMonitor;
    if (const auto memMetrics = memoryMonitor.getMetrics()) {
        info.ramTotalMb = static_cast<uint64_t>(
            std::llround(static_cast<double>(memMetrics->totalRamKb) / 1024.0));
    }

    info.kernel = readKernelRelease();
    info.distro = readDistroName();
    return info;
}

bool SessionMetadata::writeJson(const std::filesystem::path& filePath) const {
    if (filePath.has_parent_path()) {
        std::error_code ec;
        std::filesystem::create_directories(filePath.parent_path(), ec);
        if (ec) {
            return false;
        }
    }

    std::filesystem::path tmpPath = filePath;
    tmpPath += ".tmp";

    {
        std::ofstream out(tmpPath);
        if (!out.is_open()) {
            return false;
        }

        out << "{\n";
        out << "  \"schema_version\": " << schemaVersion << ",\n";
        out << "  \"engine_version\": ";
        writeJsonString(out, engineVersion);
        out << ",\n";
        out << "  \"session_id\": ";
        writeJsonString(out, sessionId);
        out << ",\n";
        out << "  \"started_at_ms\": " << startedAtMs << ",\n";
        out << "  \"ended_at_ms\": ";
        writeOptionalInt(out, endedAtMs);
        out << ",\n";
        out << "  \"duration_ms\": ";
        writeOptionalInt(out, durationMs);
        out << ",\n";
        out << "  \"stop_reason\": ";
        writeOptionalString(out, stopReason);
        out << ",\n";
        out << "  \"sample_interval_ms\": " << sampleIntervalMs << ",\n";
        out << "  \"samples_collected\": " << samplesCollected << ",\n";

        out << "  \"system\": {\n";
        out << "    \"cpu_model\": ";
        writeOptionalString(out, system.cpuModel);
        out << ",\n";
        out << "    \"ram_total_mb\": ";
        writeOptionalInt(out, system.ramTotalMb);
        out << ",\n";
        out << "    \"kernel\": ";
        writeOptionalString(out, system.kernel);
        out << ",\n";
        out << "    \"distro\": ";
        writeOptionalString(out, system.distro);
        out << "\n  },\n";

        out << "  \"gpu\": ";
        if (!gpu) {
            out << "null,\n";
        } else {
            out << "{\n";
            out << "    \"vendor\": ";
            writeJsonString(out, gpu->vendor);
            out << ",\n";
            out << "    \"name\": ";
            writeOptionalString(out, gpu->name);
            out << ",\n";
            out << "    \"driver_version\": ";
            writeOptionalString(out, gpu->driverVersion);
            out << ",\n";
            out << "    \"vram_total_mb\": ";
            if (gpu->vramTotalMb) {
                out << static_cast<int64_t>(std::llround(*gpu->vramTotalMb));
            } else {
                out << "null";
            }
            out << "\n  },\n";
        }

        out << "  \"target_process\": ";
        if (!targetProcess) {
            out << "null,\n";
        } else {
            out << "{\n";
            out << "    \"pid\": " << targetProcess->pid << ",\n";
            out << "    \"name\": ";
            writeJsonString(out, targetProcess->name);
            out << ",\n";
            out << "    \"exited\": " << (targetProcess->exited ? "true" : "false") << ",\n";
            out << "    \"steam_app_id\": ";
            writeOptionalString(out, targetProcess->steamAppId);
            out << ",\n";
            out << "    \"compat_tool\": ";
            writeOptionalString(out, targetProcess->compatTool);
            out << ",\n";
            out << "    \"launch_mode\": ";
            writeOptionalString(out, targetProcess->launchMode);
            out << ",\n";
            out << "    \"exit_code\": ";
            writeOptionalInt(out, targetProcess->exitCode);
            out << ",\n";
            out << "    \"exit_signal\": ";
            writeOptionalInt(out, targetProcess->exitSignal);
            out << ",\n";
            out << "    \"process_tree\": " << (targetProcess->processTree ? "true" : "false") << ",\n";
            out << "    \"peak_process_count\": ";
            writeOptionalInt(out, targetProcess->peakProcessCount);
            out << ",\n";
            out << "    \"primary_process_name\": ";
            writeOptionalString(out, targetProcess->primaryProcessName);
            out << ",\n";
            out << "    \"primary_pid\": ";
            writeOptionalInt(out, targetProcess->primaryPid);
            out << "\n  },\n";
        }

        out << "  \"write_timing\": ";
        if (!writeTiming) {
            out << "null,\n";
        } else {
            out << "{\n";
            out << "    \"write_count\": " << writeTiming->writeCount << ",\n";
            out << "    \"total_duration_us\": ";
            writeJsonDouble(out, writeTiming->totalDurationUs, 1);
            out << ",\n";
            out << "    \"avg_duration_us\": ";
            writeJsonDouble(out, writeTiming->avgDurationUs, 1);
            out << ",\n";
            out << "    \"max_duration_us\": ";
            writeJsonDouble(out, writeTiming->maxDurationUs, 1);
            out << "\n  },\n";
        }

        out << "  \"engine_self_overhead\": ";
        if (!engineSelfOverhead) {
            out << "null\n";
        } else {
            out << "{\n";
            out << "    \"user_cpu_ms\": ";
            writeJsonDouble(out, engineSelfOverhead->userCpuMs, 3);
            out << ",\n";
            out << "    \"system_cpu_ms\": ";
            writeJsonDouble(out, engineSelfOverhead->systemCpuMs, 3);
            out << ",\n";
            out << "    \"total_cpu_ms\": ";
            writeJsonDouble(out, engineSelfOverhead->totalCpuMs, 3);
            out << ",\n";
            out << "    \"cpu_percent_of_wall\": ";
            writeJsonDouble(out, engineSelfOverhead->cpuPercentOfWall, 3);
            out << ",\n";
            out << "    \"rss_mb\": ";
            writeOptionalDouble(out, engineSelfOverhead->rssMb, 2);
            out << ",\n";
            out << "    \"peak_rss_mb\": ";
            writeOptionalDouble(out, engineSelfOverhead->peakRssMb, 2);
            out << "\n  }\n";
        }

        out << "}\n";
        out.flush();
        if (!out.good()) {
            out.close();
            std::error_code removeEc;
            std::filesystem::remove(tmpPath, removeEc);
            return false;
        }
    }

    std::error_code ec;
    std::filesystem::rename(tmpPath, filePath, ec);
    if (ec) {
        std::error_code removeEc;
        std::filesystem::remove(tmpPath, removeEc);
        return false;
    }
    return true;
}
