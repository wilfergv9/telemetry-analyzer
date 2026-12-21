#include "core/SessionMetadata.hpp"

#include "core/MemoryMonitor.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <charconv>
#include <cmath>
#include <fstream>
#include <iomanip>
#include <locale>
#include <ostream>
#include <sstream>
#include <string_view>
#include <sys/utsname.h>
#include <system_error>
#include <tuple>
#include <vector>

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

struct EdidTiming {
    int width{0};
    int height{0};
    double refreshHz{0.0};
};

bool parseConnectorName(std::string_view dirName, std::string& connectorOut) {
    if (dirName.size() <= 5 || dirName.substr(0, 4) != "card") {
        return false;
    }
    std::size_t pos = 4;
    while (pos < dirName.size() && std::isdigit(static_cast<unsigned char>(dirName[pos]))) {
        ++pos;
    }
    if (pos == 4 || pos >= dirName.size() || dirName[pos] != '-') {
        return false;
    }
    const std::string_view rest = dirName.substr(pos + 1);
    if (rest.empty()) {
        return false;
    }
    connectorOut = std::string(rest);
    return true;
}

std::optional<std::string> readFirstLineTrimmed(const std::filesystem::path& path) {
    std::ifstream file(path);
    if (!file.is_open()) {
        return std::nullopt;
    }
    std::string line;
    if (!std::getline(file, line)) {
        return std::nullopt;
    }
    const auto trimmed = trimView(line);
    if (trimmed.empty()) {
        return std::nullopt;
    }
    return std::string(trimmed);
}

bool parseModeResolution(std::string_view line, int& widthOut, int& heightOut) {
    line = trimView(line);
    const std::size_t xPos = line.find('x');
    if (xPos == std::string_view::npos || xPos == 0 || xPos + 1 >= line.size()) {
        return false;
    }
    int w = 0;
    const auto [wPtr, wEc] = std::from_chars(line.data(), line.data() + xPos, w);
    if (wEc != std::errc{} || wPtr != line.data() + xPos || w <= 0) {
        return false;
    }
    std::size_t hEnd = xPos + 1;
    while (hEnd < line.size() && std::isdigit(static_cast<unsigned char>(line[hEnd]))) {
        ++hEnd;
    }
    if (hEnd == xPos + 1) {
        return false;
    }
    int h = 0;
    const auto [hPtr, hEc] = std::from_chars(line.data() + xPos + 1, line.data() + hEnd, h);
    if (hEc != std::errc{} || hPtr != line.data() + hEnd || h <= 0) {
        return false;
    }
    widthOut = w;
    heightOut = h;
    return true;
}

void appendDtdTiming(const std::uint8_t* blk, std::vector<EdidTiming>& out) {
    const unsigned int pclk10kHz =
        static_cast<unsigned int>(blk[0]) | (static_cast<unsigned int>(blk[1]) << 8u);
    if (pclk10kHz == 0) {
        return;
    }
    const int ha = static_cast<int>(blk[2]) | ((static_cast<int>(blk[4]) & 0xF0) << 4);
    const int hb = static_cast<int>(blk[3]) | ((static_cast<int>(blk[4]) & 0x0F) << 8);
    const int va = static_cast<int>(blk[5]) | ((static_cast<int>(blk[7]) & 0xF0) << 4);
    const int vb = static_cast<int>(blk[6]) | ((static_cast<int>(blk[7]) & 0x0F) << 8);
    const int htot = ha + hb;
    const int vtot = va + vb;
    if (ha <= 0 || va <= 0 || htot <= 0 || vtot <= 0) {
        return;
    }
    const double hz = (static_cast<double>(pclk10kHz) * 10000.0) /
                      (static_cast<double>(htot) * static_cast<double>(vtot));
    if (std::isfinite(hz) && hz >= 20.0 && hz <= 1000.0) {
        out.push_back(EdidTiming{ha, va, hz});
    }
}

std::vector<EdidTiming> parseEdidTimings(const std::filesystem::path& edidPath) {
    std::vector<EdidTiming> timings;
    std::ifstream file(edidPath, std::ios::binary);
    if (!file.is_open()) {
        return timings;
    }

    std::array<std::uint8_t, 4096> buf{};
    file.read(reinterpret_cast<char*>(buf.data()), static_cast<std::streamsize>(buf.size()));
    const auto bytesRead = static_cast<std::size_t>(file.gcount());
    if (bytesRead < 128) {
        return timings;
    }

    static constexpr std::array<std::uint8_t, 8> kEdidMagic = {
        0x00, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0x00};
    for (std::size_t i = 0; i < kEdidMagic.size(); ++i) {
        if (buf[i] != kEdidMagic[i]) {
            return timings;
        }
    }

    for (std::size_t off : {54u, 72u, 90u, 108u}) {
        appendDtdTiming(buf.data() + off, timings);
    }

    const std::size_t totalBlocks = bytesRead / 128;
    for (std::size_t blkIdx = 1; blkIdx < totalBlocks; ++blkIdx) {
        const std::uint8_t* ext = buf.data() + blkIdx * 128;
        const std::uint8_t extTag = ext[0];
        if (extTag == 0x02) {  // CTA-861 extension
            const std::size_t dtdStart = ext[2];
            if (dtdStart >= 4 && dtdStart <= 109) {
                for (std::size_t pos = dtdStart; pos + 18 <= 127; pos += 18) {
                    if (ext[pos] == 0 && ext[pos + 1] == 0) {
                        break;
                    }
                    appendDtdTiming(ext + pos, timings);
                }
            }
        } else if (extTag == 0x70) {  // DisplayID extension
            const std::size_t sectionBytes = std::min<std::size_t>(ext[1], 121u);
            const std::size_t sectionEnd = 5 + sectionBytes;
            std::size_t idx = 5;
            while (idx + 3 <= sectionEnd) {
                const std::uint8_t dataTag = ext[idx];
                const std::size_t dataLen = ext[idx + 2];
                if (idx + 3 + dataLen > sectionEnd) {
                    break;
                }
                // Type I (0x03, 10 kHz units) and Type VII (0x22, 1 kHz units) 20-byte detailed timings
                if ((dataTag == 0x03 || dataTag == 0x22) && dataLen >= 20) {
                    const double unitHz = (dataTag == 0x22) ? 1000.0 : 10000.0;
                    const std::uint8_t* payload = ext + idx + 3;
                    for (std::size_t p = 0; p + 20 <= dataLen; p += 20) {
                        const std::uint8_t* d = payload + p;
                        const std::uint32_t pclk =
                            (static_cast<std::uint32_t>(d[0]) |
                             (static_cast<std::uint32_t>(d[1]) << 8u) |
                             (static_cast<std::uint32_t>(d[2]) << 16u)) + 1u;
                        const int ha = (static_cast<int>(d[4]) | (static_cast<int>(d[5]) << 8)) + 1;
                        const int hb = (static_cast<int>(d[6]) | (static_cast<int>(d[7]) << 8)) + 1;
                        const int va = (static_cast<int>(d[12]) | (static_cast<int>(d[13]) << 8)) + 1;
                        const int vb = (static_cast<int>(d[14]) | (static_cast<int>(d[15]) << 8)) + 1;
                        const int htot = ha + hb;
                        const int vtot = va + vb;
                        if (ha > 0 && va > 0 && htot > 0 && vtot > 0) {
                            const double hz = (static_cast<double>(pclk) * unitHz) /
                                              (static_cast<double>(htot) * static_cast<double>(vtot));
                            if (std::isfinite(hz) && hz >= 20.0 && hz <= 1000.0) {
                                timings.push_back(EdidTiming{ha, va, hz});
                            }
                        }
                    }
                }
                idx += 3 + dataLen;
            }
        }
    }

    return timings;
}

}  // namespace

std::optional<DisplayInfo> SessionMetadata::detectPrimaryDisplay(
    const std::filesystem::path& drmRoot) {
    std::error_code ec;
    if (!std::filesystem::is_directory(drmRoot, ec)) {
        return std::nullopt;
    }

    struct Candidate {
        bool enabled{false};
        std::int64_t pixelArea{0};
        DisplayInfo info;
    };

    std::vector<Candidate> candidates;
    for (const auto& entry : std::filesystem::directory_iterator(drmRoot, ec)) {
        if (ec) {
            break;
        }
        std::error_code dirEc;
        if (!entry.is_directory(dirEc)) {
            continue;
        }
        std::string connector;
        if (!parseConnectorName(entry.path().filename().string(), connector)) {
            continue;
        }

        const auto status = readFirstLineTrimmed(entry.path() / "status");
        if (!status || *status != "connected") {
            continue;
        }
        const auto enabledText = readFirstLineTrimmed(entry.path() / "enabled");
        const bool isEnabled = enabledText && (*enabledText == "enabled");

        int targetW = 0;
        int targetH = 0;
        {
            std::ifstream modesFile(entry.path() / "modes");
            std::string modeLine;
            while (modesFile.is_open() && std::getline(modesFile, modeLine)) {
                if (parseModeResolution(modeLine, targetW, targetH)) {
                    break;
                }
            }
        }

        const auto timings = parseEdidTimings(entry.path() / "edid");
        if ((targetW <= 0 || targetH <= 0) && !timings.empty()) {
            targetW = timings.front().width;
            targetH = timings.front().height;
        }

        DisplayInfo disp;
        disp.connector = std::move(connector);
        if (targetW > 0 && targetH > 0) {
            disp.resolution = std::to_string(targetW) + "x" + std::to_string(targetH);
        }

        double maxMatchedHz = 0.0;
        double maxAnyHz = 0.0;
        for (const auto& t : timings) {
            if (t.refreshHz > maxAnyHz) {
                maxAnyHz = t.refreshHz;
            }
            if (targetW > 0 && targetH > 0 && t.width == targetW && t.height == targetH &&
                t.refreshHz > maxMatchedHz) {
                maxMatchedHz = t.refreshHz;
            }
        }
        const double chosenHz = (maxMatchedHz > 0.0) ? maxMatchedHz : maxAnyHz;
        if (chosenHz > 0.0) {
            disp.maxRefreshHz = std::round(chosenHz * 100.0) / 100.0;
        }

        Candidate cand;
        cand.enabled = isEnabled;
        cand.pixelArea = static_cast<std::int64_t>(targetW) * static_cast<std::int64_t>(targetH);
        cand.info = std::move(disp);
        candidates.push_back(std::move(cand));
    }

    if (candidates.empty()) {
        return std::nullopt;
    }

    const auto bestIt = std::max_element(
        candidates.begin(),
        candidates.end(),
        [](const Candidate& a, const Candidate& b) {
            if (a.enabled != b.enabled) {
                return !a.enabled && b.enabled;
            }
            if (a.pixelArea != b.pixelArea) {
                return a.pixelArea < b.pixelArea;
            }
            const double hzA = a.info.maxRefreshHz.value_or(0.0);
            const double hzB = b.info.maxRefreshHz.value_or(0.0);
            if (std::abs(hzA - hzB) > 1e-6) {
                return hzA < hzB;
            }
            return a.info.connector > b.info.connector;
        });

    return bestIt->info;
}

SystemInfo SessionMetadata::collectSystemInfo(
    const std::filesystem::path& drmRoot,
    const std::filesystem::path& meminfoPath) {
    SystemInfo info;
    info.cpuModel = readCpuModel();

    MemoryMonitor memoryMonitor(meminfoPath);
    if (const auto memMetrics = memoryMonitor.getMetrics()) {
        info.ramTotalMb = static_cast<uint64_t>(
            std::llround(static_cast<double>(memMetrics->totalRamKb) / 1024.0));
        if (memMetrics->hasSwapInfo) {
            info.swapTotalMb = static_cast<uint64_t>(
                std::llround(static_cast<double>(memMetrics->totalSwapKb) / 1024.0));
        }
    }

    info.kernel = readKernelRelease();
    info.distro = readDistroName();
    info.display = detectPrimaryDisplay(drmRoot);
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
        out << "    \"swap_total_mb\": ";
        writeOptionalInt(out, system.swapTotalMb);
        out << ",\n";
        out << "    \"kernel\": ";
        writeOptionalString(out, system.kernel);
        out << ",\n";
        out << "    \"distro\": ";
        writeOptionalString(out, system.distro);
        out << ",\n";
        out << "    \"display\": ";
        if (!system.display) {
            out << "null\n";
        } else {
            out << "{\n";
            out << "      \"connector\": ";
            writeJsonString(out, system.display->connector);
            out << ",\n";
            out << "      \"resolution\": ";
            writeOptionalString(out, system.display->resolution);
            out << ",\n";
            out << "      \"max_refresh_hz\": ";
            writeOptionalDouble(out, system.display->maxRefreshHz, 2);
            out << "\n    }\n";
        }
        out << "  },\n";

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
