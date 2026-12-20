#include "core/TelemetryEngine.hpp"
#include "core/CsvSessionWriter.hpp"
#include "core/ProcessLauncher.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/SessionMetadata.hpp"
#include <algorithm>
#include <atomic>
#include <cctype>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstdlib>
#include <filesystem>
#include <iomanip>
#include <iostream>
#include <optional>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>

namespace {

volatile std::sig_atomic_t gStopSignal = 0;
volatile std::sig_atomic_t gStopCount = 0;

void handleStopSignal(int signum) {
    if (gStopSignal == 0) {
        gStopSignal = signum;
    }
    const int currentCount = gStopCount;
    gStopCount = currentCount + 1;
}

std::optional<std::string> readProcessOrSelfEnv(ProcessMonitor& monitor,
                                                int pid,
                                                const char* key) {
    if (auto value = monitor.getEnvironmentValue(pid, key)) {
        if (!value->empty()) {
            return value;
        }
    }
    if (const char* inherited = std::getenv(key)) {
        if (inherited[0] != '\0') {
            return std::string(inherited);
        }
    }
    return std::nullopt;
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
    CliOptions options;
    std::string parseError;
    if (!parseCliArgs(argc, argv, options, parseError)) {
        std::cerr << "[Error] " << parseError << "\n\n"
                  << cliUsage(argc > 0 && argv[0] ? argv[0] : "telemetry_engine");
        return 2;
    }
    if (options.showHelp) {
        std::cout << cliUsage(argc > 0 && argv[0] ? argv[0] : "telemetry_engine");
        return 0;
    }

    constexpr std::chrono::milliseconds kSampleInterval{250};

    ProcessMonitor processMonitor;
    std::optional<int> targetPid = options.targetPid;
    std::optional<TargetProcessInfo> targetProcessInfo;

    if (options.mode == RunMode::AttachPid && targetPid) {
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
            *targetPid, processName, false, steamAppId, compatTool, "attach", std::nullopt, std::nullopt};
    }

    TelemetryEngine engine(kSampleInterval);

    if (!engine.initialize()) {
        std::cerr << "[Error] Initialization failed." << std::endl;
        return 1;
    }

    struct sigaction stopAction {};
    stopAction.sa_handler = handleStopSignal;
    sigemptyset(&stopAction.sa_mask);
    ::sigaction(SIGINT, &stopAction, nullptr);
    ::sigaction(SIGTERM, &stopAction, nullptr);

    ChildProcess childProcess;
    if (options.mode == RunMode::LaunchCommand) {
        std::string spawnError;
        int spawnFailureExitCode = 1;
        if (!childProcess.spawn(options.commandArgs, spawnError, spawnFailureExitCode)) {
            std::cerr << "[Error] " << spawnError << std::endl;
            return spawnFailureExitCode;
        }

        targetPid = static_cast<int>(childProcess.pid());
        std::string processName = processMonitor.getExecutableName(*targetPid)
                                      .value_or(extractCommandBasename(options.commandArgs.front()));
        if (processName.empty()) {
            processName = options.commandArgs.front();
        }

        std::optional<std::string> steamAppId =
            readProcessOrSelfEnv(processMonitor, *targetPid, "SteamAppId");
        if (!steamAppId) {
            steamAppId = readProcessOrSelfEnv(processMonitor, *targetPid, "STEAM_COMPAT_APP_ID");
        }

        std::optional<std::string> compatTool;
        if (const auto toolPaths =
                readProcessOrSelfEnv(processMonitor, *targetPid, "STEAM_COMPAT_TOOL_PATHS")) {
            compatTool = extractProtonCompatTool(*toolPaths);
        }

        std::cout << "[Main] Launched process " << processName
                  << " (PID " << *targetPid << ")" << std::endl;
        targetProcessInfo = TargetProcessInfo{
            *targetPid, processName, false, steamAppId, compatTool, "wrapper", std::nullopt, std::nullopt};
    }

    if (targetPid) {
        engine.setTargetPid(*targetPid);
    }

    const std::filesystem::path sessionDir = CsvSessionWriter::makeSessionPath(options.sessionsDir);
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
    const auto selfStart = ProcessMonitor::captureSelfResourceUsage();
    engine.start();

    std::optional<ChildExitStatus> childExit;
    if (options.mode == RunMode::LaunchCommand) {
        bool signalForwarded = false;
        std::chrono::steady_clock::time_point signalSentAt{};
        constexpr auto kSignalGracePeriod = std::chrono::seconds(5);

        while (true) {
            childExit = childProcess.tryWait();
            if (childExit) {
                break;
            }

            const int stopSig = gStopSignal;
            const int stopCount = gStopCount;
            if (stopSig != 0) {
                if (!signalForwarded) {
                    childProcess.sendSignal(stopSig);
                    signalForwarded = true;
                    signalSentAt = std::chrono::steady_clock::now();
                } else if (stopCount > 1 ||
                           (std::chrono::steady_clock::now() - signalSentAt) >= kSignalGracePeriod) {
                    childProcess.sendSignal(SIGKILL);
                    childExit = childProcess.wait();
                    break;
                }
            }

            std::this_thread::sleep_for(std::chrono::milliseconds(20));
        }
    } else {
        while (!gStopSignal && !processExited.load(std::memory_order_acquire)) {
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
        }
    }

    std::cout << "[Main] Stopping engine..." << std::endl;
    engine.stop();

    const auto endWallTime = std::chrono::system_clock::now();
    const auto endSteadyTime = std::chrono::steady_clock::now();

    const bool targetProcessExited =
        (options.mode == RunMode::LaunchCommand)
            ? childExit.has_value()
            : processExited.load(std::memory_order_acquire);

    if (targetProcessExited && targetPid) {
        std::cout << "[Main] Target process " << *targetPid << " exited." << std::endl;
        std::string details = "pid=" + std::to_string(*targetPid);
        std::chrono::system_clock::time_point eventTimestamp = processExitTime;
        if (childExit) {
            eventTimestamp = childExit->timestamp;
            if (childExit->exitCode) {
                details += " exit_code=" + std::to_string(*childExit->exitCode);
            } else if (childExit->termSignal) {
                details += " exit_signal=" + std::to_string(*childExit->termSignal);
            }
        }
        if (!writer.writeEvent(eventTimestamp, "process_exit", details)) {
            std::cerr << "[Error] Could not write process_exit event." << std::endl;
        }
    }

    writer.close();
    const auto selfEnd = ProcessMonitor::captureSelfResourceUsage();
    const double selfWallMs =
        std::chrono::duration<double, std::milli>(endSteadyTime - startSteadyTime).count();
    const auto selfDelta =
        ProcessMonitor::computeSelfResourceDelta(selfStart, selfEnd, selfWallMs);

    metadata.endedAtMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        endWallTime.time_since_epoch()).count();
    metadata.durationMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        endSteadyTime - startSteadyTime).count();
    if (gStopSignal == SIGINT) {
        metadata.stopReason = "sigint";
    } else if (gStopSignal == SIGTERM) {
        metadata.stopReason = "sigterm";
    } else if (targetProcessExited) {
        metadata.stopReason = "process_exit";
    } else {
        metadata.stopReason = "stopped";
    }
    const auto writeStats = writer.writeTimingStats();
    metadata.samplesCollected = writer.samplesWritten();
    metadata.writeTiming = writeStats;
    metadata.engineSelfOverhead = selfDelta;
    if (metadata.targetProcess) {
        metadata.targetProcess->exited = targetProcessExited;
        if (childExit) {
            metadata.targetProcess->exitCode = childExit->exitCode;
            metadata.targetProcess->exitSignal = childExit->termSignal;
        }
    }
    if (!writer.writeMetadata(metadata)) {
        std::cerr << "[Error] Could not update metadata.json." << std::endl;
    }

    auto samples = engine.getSamples();
    std::cout << "[Main] Capture finished. Total samples collected: " << writer.samplesWritten() << std::endl;
    if (writeStats.writeCount > 0) {
        std::cout << "[Main] CSV write+flush overhead (" << writeStats.writeCount << " writes): "
                  << std::fixed << std::setprecision(1)
                  << "avg " << writeStats.avgDurationUs << " us, "
                  << "max " << writeStats.maxDurationUs << " us, "
                  << "total " << std::setprecision(3) << (writeStats.totalDurationUs / 1000.0) << " ms"
                  << std::endl;
    }
    std::cout << "[Main] Engine self-overhead: CPU "
              << std::fixed << std::setprecision(2) << selfDelta.cpuPercentOfWall << "% ("
              << std::setprecision(1) << selfDelta.totalCpuMs << " ms total: user "
              << selfDelta.userCpuMs << " ms, sys " << selfDelta.systemCpuMs << " ms), RSS "
              << formatOptional(selfDelta.rssMb, 1, " MB") << ", peak RSS "
              << formatOptional(selfDelta.peakRssMb, 1, " MB")
              << std::endl;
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

    return childExit ? childExit->wrapperExitCode() : 0;
}