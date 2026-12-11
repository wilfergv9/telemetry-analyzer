#include "core/TelemetryEngine.hpp"
#include "core/CsvSessionWriter.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/SessionMetadata.hpp"
#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <filesystem>
#include <iomanip>
#include <iostream>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>

namespace {

volatile std::sig_atomic_t gStopRequested = 0;

void handleSigint(int) {
    gStopRequested = 1;
}

bool containsCaseInsensitive(std::string_view haystack, std::string_view needle) {
    if (needle.empty() || haystack.size() < needle.size()) {
        return false;
    }

    const auto it = std::search(
        haystack.begin(), haystack.end(),
        needle.begin(), needle.end(),
        [](unsigned char a, unsigned char b) {
            return std::tolower(a) == std::tolower(b);
        });
    return it != haystack.end();
}

// Extracts only the directory name of the first entry in a ':'-separated list containing "proton"
std::optional<std::string> extractProtonCompatTool(std::string_view toolPaths) {
    std::size_t pos = 0;
    while (pos < toolPaths.size()) {
        const std::size_t colon = toolPaths.find(':', pos);
        const std::size_t end = (colon == std::string_view::npos) ? toolPaths.size() : colon;
        std::string_view entry = toolPaths.substr(pos, end - pos);

        while (!entry.empty() && entry.back() == '/') {
            entry.remove_suffix(1);
        }

        const std::size_t slash = entry.rfind('/');
        const std::string_view dirName =
            (slash == std::string_view::npos) ? entry : entry.substr(slash + 1);
        if (!dirName.empty() && containsCaseInsensitive(dirName, "proton")) {
            return std::string(dirName);
        }

        if (colon == std::string_view::npos) {
            break;
        }
        pos = colon + 1;
    }

    return std::nullopt;
}

}  // namespace

std::string formatOptional(const std::optional<double>& value,
                           int decimals, const std::string& unit) {
    if (!value) return "N/D";
    std::ostringstream out;
    out << std::fixed << std::setprecision(decimals) << *value << unit;
    return out.str();
}

std::string formatOptional(const std::optional<uint32_t>& value) {
    if (!value) return "N/D";
    return std::to_string(*value);
}

int main(int argc, char* argv[]) {
    // Optional first argument: PID of the process to monitor
    std::optional<int> targetPid;
    if (argc > 1) {
        try {
            targetPid = std::stoi(argv[1]);
        } catch (const std::exception&) {
            std::cerr << "[Error] Invalid PID: " << argv[1] << std::endl;
            return 1;
        }
    }

    constexpr std::chrono::milliseconds kSampleInterval{250};

    ProcessMonitor processMonitor;
    std::optional<TargetProcessInfo> targetProcessInfo;
    if (targetPid) {
        auto info = processMonitor.getMetrics(*targetPid);
        if (!info) {
            std::cerr << "[Error] Process " << *targetPid << " not found." << std::endl;
            return 1;
        }
        const std::string processName =
            processMonitor.getExecutableName(*targetPid).value_or(info->name);
        std::optional<std::string> steamAppId =
            processMonitor.getEnvironmentValue(*targetPid, "SteamAppId");
        if (!steamAppId || steamAppId->empty()) {
            steamAppId = processMonitor.getEnvironmentValue(*targetPid, "STEAM_COMPAT_APP_ID");
        }
        if (steamAppId && steamAppId->empty()) {
            steamAppId.reset();
        }

        std::optional<std::string> compatTool;
        if (const auto toolPaths =
                processMonitor.getEnvironmentValue(*targetPid, "STEAM_COMPAT_TOOL_PATHS")) {
            compatTool = extractProtonCompatTool(*toolPaths);
        }

        std::cout << "[Main] Monitoring process " << processName
                  << " (PID " << info->pid << ")" << std::endl;
        targetProcessInfo = TargetProcessInfo{
            *targetPid, processName, false, steamAppId, compatTool};
    }

    TelemetryEngine engine(kSampleInterval);

    if (!engine.initialize()) {
        std::cerr << "[Error] Initialization failed." << std::endl;
        return 1;
    }

    if (targetPid) {
        engine.setTargetPid(*targetPid);
    }

    const std::filesystem::path sessionDir = CsvSessionWriter::makeSessionPath("sessions");
    CsvSessionWriter writer;
    if (!writer.open(sessionDir)) {
        std::cerr << "[Error] Could not open session directory: " << sessionDir << std::endl;
        return 1;
    }

    std::atomic<bool> processExited{false};
    std::chrono::system_clock::time_point processExitTime{};

    engine.setSampleCallback([&writer](const TelemetrySample& sample) {
        writer.writeSample(sample);
    });
    engine.setProcessExitCallback([&processExited, &processExitTime](int, std::chrono::system_clock::time_point exitTime) {
        processExitTime = exitTime;
        processExited.store(true, std::memory_order_release);
    });

    std::signal(SIGINT, handleSigint);

    const auto startWallTime = std::chrono::system_clock::now();
    const auto startSteadyTime = std::chrono::steady_clock::now();

    SessionMetadata metadata;
    metadata.engineVersion = TELEMETRY_ENGINE_VERSION;
    metadata.sessionId = sessionDir.filename().string();
    metadata.startedAtMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        startWallTime.time_since_epoch()).count();
    metadata.sampleIntervalMs = kSampleInterval.count();
    metadata.samplesCollected = 0;
    metadata.system = SessionMetadata::collectSystemInfo();
    metadata.gpu = engine.getGpuInfo();
    metadata.targetProcess = targetProcessInfo;

    if (!writer.writeMetadata(metadata)) {
        std::cerr << "[Error] Could not write initial metadata.json." << std::endl;
    }

    std::cout << "[Main] Starting telemetry engine in background (Ctrl+C to stop)..." << std::endl;
    engine.start();

    while (!gStopRequested && !processExited.load(std::memory_order_acquire)) {
        std::this_thread::sleep_for(std::chrono::milliseconds(200));
    }

    std::cout << "[Main] Stopping engine..." << std::endl;
    engine.stop();

    const auto endWallTime = std::chrono::system_clock::now();
    const auto endSteadyTime = std::chrono::steady_clock::now();

    const bool targetProcessExited = processExited.load(std::memory_order_acquire);
    if (targetProcessExited && targetPid) {
        std::cout << "[Main] Target process " << *targetPid << " exited." << std::endl;
        if (!writer.writeEvent(processExitTime, "process_exit", "pid=" + std::to_string(*targetPid))) {
            std::cerr << "[Error] Could not write process_exit event." << std::endl;
        }
    }

    writer.close();

    metadata.endedAtMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        endWallTime.time_since_epoch()).count();
    metadata.durationMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        endSteadyTime - startSteadyTime).count();
    metadata.stopReason = targetProcessExited ? "process_exit" : "sigint";
    metadata.samplesCollected = writer.samplesWritten();
    if (metadata.targetProcess) {
        metadata.targetProcess->exited = targetProcessExited;
    }
    if (!writer.writeMetadata(metadata)) {
        std::cerr << "[Error] Could not update metadata.json." << std::endl;
    }

    auto samples = engine.getSamples();
    std::cout << "[Main] Capture finished. Total samples collected: " << writer.samplesWritten() << std::endl;
    const auto writeStats = writer.writeTimingStats();
    if (writeStats.writeCount > 0) {
        std::cout << "[Main] CSV write+flush overhead (" << writeStats.writeCount << " writes): "
                  << std::fixed << std::setprecision(1)
                  << "avg " << writeStats.avgDurationUs << " us, "
                  << "max " << writeStats.maxDurationUs << " us, "
                  << "total " << std::setprecision(3) << (writeStats.totalDurationUs / 1000.0) << " ms"
                  << std::endl;
    }
    std::cout << std::endl;

    std::cout << std::left
              << std::setw(8)  << "Index"
              << std::setw(14) << "CPU (%)"
              << std::setw(14) << "CPU Temp"
              << std::setw(16) << "RAM Used (MB)"
              << std::setw(12) << "RAM (%)"
              << std::setw(12) << "GPU (%)"
              << std::setw(14) << "GPU Temp"
              << std::setw(12) << "VRAM (MB)";
    if (targetPid) {
        std::cout << std::setw(10) << "Threads"
                  << std::setw(14) << "Proc RSS";
    }
    std::cout << std::endl;
    std::cout << std::string(targetPid ? 126 : 102, '-') << std::endl;

    for (size_t i = 0; i < samples.size(); ++i) {
        const auto& s = samples[i];
        std::cout << std::left << std::setw(8) << (i + 1)
                  << std::setw(14) << formatOptional(s.cpuUsagePercentage, 1, "")
                  << std::setw(14) << formatOptional(s.cpuTemperatureCelsius, 1, " °C")
                  << std::setw(16) << formatOptional(s.ramUsageMb, 0, "")
                  << std::setw(12) << formatOptional(s.ramUsagePercentage, 1, "")
                  << std::setw(12) << formatOptional(s.gpuUsagePercentage, 1, "")
                  << std::setw(14) << formatOptional(s.gpuTemperatureCelsius, 1, " °C")
                  << std::setw(12) << formatOptional(s.vramUsedMb, 0, "");
        if (targetPid) {
            std::cout << std::setw(10) << formatOptional(s.processThreads)
                      << std::setw(14) << formatOptional(s.processRssMb, 1, " MB");
        }
        std::cout << std::endl;
    }

    return 0;
}