#include "core/CPUMonitor.hpp"
#include "core/CsvSessionWriter.hpp"
#include "core/MemoryMonitor.hpp"
#include "core/ProcessLauncher.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/SessionMetadata.hpp"
#include "core/SysfsGpuMonitor.hpp"
#include "core/TelemetryEngine.hpp"

#include <atomic>
#include <cerrno>
#include <chrono>
#include <cmath>
#include <csignal>
#include <cstdlib>
#include <fcntl.h>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <optional>
#include <string>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>
#include <vector>

namespace {

void require(bool condition, const char* expr, int line) {
    if (!condition) {
        std::cerr << "[FAIL] Line " << line << ": " << expr << std::endl;
        std::exit(1);
    }
}

#define REQUIRE(cond) require((cond), #cond, __LINE__)

struct TempDirGuard {
    std::filesystem::path path;
    ~TempDirGuard() {
        std::error_code ec;
        std::filesystem::remove_all(path, ec);
    }
};

std::filesystem::path makeTempTestDir(const std::string& suffix) {
    const auto stamp = std::chrono::steady_clock::now().time_since_epoch().count();
    return std::filesystem::temp_directory_path() /
           ("telemetry_analyzer_cpp_test_" + suffix + "_" + std::to_string(getpid()) + "_" +
            std::to_string(stamp));
}

void testEngineIsRunningTransitions() {
    TelemetryEngine engine(std::chrono::milliseconds(10), 16);

    // Before initialize(), isRunning() is false and start() is a safe no-op
    REQUIRE(!engine.isRunning());
    engine.start();
    REQUIRE(!engine.isRunning());
    engine.stop();
    REQUIRE(!engine.isRunning());

    REQUIRE(engine.initialize());
    REQUIRE(!engine.isRunning());

    std::atomic<int> callbackCalls{0};
    std::atomic<bool> observedRunningInCallback{false};
    engine.setSampleCallback([&](const TelemetrySample&) {
        observedRunningInCallback.store(engine.isRunning(), std::memory_order_release);
        callbackCalls.fetch_add(1, std::memory_order_relaxed);
    });

    engine.start();
    REQUIRE(engine.isRunning());

    // Duplicate start() and initialize() while running are ignored cleanly
    engine.start();
    REQUIRE(!engine.initialize());
    REQUIRE(engine.isRunning());

    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (callbackCalls.load(std::memory_order_relaxed) < 2 &&
           std::chrono::steady_clock::now() < deadline) {
        std::this_thread::sleep_for(std::chrono::milliseconds(5));
    }
    REQUIRE(callbackCalls.load(std::memory_order_relaxed) >= 2);
    REQUIRE(observedRunningInCallback.load(std::memory_order_acquire));

    engine.stop();
    REQUIRE(!engine.isRunning());

    // Repeated stop() calls are idempotent
    engine.stop();
    REQUIRE(!engine.isRunning());

    // Restarting after stop() transitions cleanly back to true and false
    engine.start();
    REQUIRE(engine.isRunning());
    engine.stop();
    REQUIRE(!engine.isRunning());

    // Destructor stops a still-running engine cleanly without explicit stop()
    {
        TelemetryEngine scopedEngine(std::chrono::milliseconds(10), 8);
        REQUIRE(scopedEngine.initialize());
        scopedEngine.start();
        REQUIRE(scopedEngine.isRunning());
    }
}

void testWriterTimingStatsAndSchema() {
    TempDirGuard tempDir{makeTempTestDir("writer")};

    CsvSessionWriter writer;
    REQUIRE(writer.samplesWritten() == 0);
    const auto initialStats = writer.writeTimingStats();
    REQUIRE(initialStats.writeCount == 0);
    REQUIRE(initialStats.totalDurationUs == 0.0);
    REQUIRE(initialStats.avgDurationUs == 0.0);
    REQUIRE(initialStats.maxDurationUs == 0.0);

    // Closed writer ignores writeSample() without incrementing counters
    TelemetrySample sample;
    sample.timestamp = std::chrono::system_clock::now();
    sample.cpuUsagePercentage = 12.3;
    sample.cpuTemperatureCelsius = 45.0;
    sample.ramUsageMb = 8192.0;
    sample.ramUsagePercentage = 34.5;
    sample.gpuUsagePercentage = 55.0;
    sample.gpuTemperatureCelsius = 60.0;
    sample.vramUsedMb = 1024.0;
    sample.vramUsagePercentage = 16.7;
    sample.gpuPowerWatts = 35.2;
    sample.gpuClockMhz = 1500;
    sample.gpuThrottleReasons = 4;
    writer.writeSample(sample);
    REQUIRE(writer.samplesWritten() == 0);
    REQUIRE(writer.writeTimingStats().writeCount == 0);

    const auto sessionDir = tempDir.path / "session_01";
    REQUIRE(writer.open(sessionDir));

    constexpr std::size_t kWrites = 25;
    for (std::size_t i = 0; i < kWrites; ++i) {
        sample.timestamp += std::chrono::milliseconds(250);
        writer.writeSample(sample);
    }
    writer.close();

    REQUIRE(writer.samplesWritten() == kWrites);
    const auto stats = writer.writeTimingStats();
    REQUIRE(stats.writeCount == kWrites);
    REQUIRE(stats.totalDurationUs > 0.0);
    REQUIRE(stats.avgDurationUs > 0.0);
    REQUIRE(stats.maxDurationUs >= stats.avgDurationUs);

    std::cout << "[Test] Sample write+flush (" << stats.writeCount << " writes): "
              << std::fixed << std::setprecision(1)
              << "avg " << stats.avgDurationUs << " us, "
              << "max " << stats.maxDurationUs << " us, "
              << "total " << std::setprecision(3) << (stats.totalDurationUs / 1000.0) << " ms"
              << std::endl;

    // Verify samples.csv still uses the exact 14-column schema
    std::ifstream samplesIn(sessionDir / "samples.csv");
    REQUIRE(samplesIn.is_open());
    std::string header;
    REQUIRE(static_cast<bool>(std::getline(samplesIn, header)));
    REQUIRE(header ==
            "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
            "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,vram_used_mb,"
            "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons,cpu_max_core_percent,"
            "swap_used_mb,swap_used_percent");

    // Verify metadata.json keeps schema_version 1 and defaults optional overhead fields to null
    SessionMetadata meta;
    meta.engineVersion = TELEMETRY_ENGINE_VERSION;
    meta.sessionId = "session_01";
    meta.startedAtMs = 1000;
    REQUIRE(writer.writeMetadata(meta));
    std::ifstream metaIn(sessionDir / "metadata.json");
    std::string metaText((std::istreambuf_iterator<char>(metaIn)),
                         std::istreambuf_iterator<char>());
    REQUIRE(metaText.find("\"schema_version\": 1") != std::string::npos);
    REQUIRE(metaText.find("\"engine_version\": \"" TELEMETRY_ENGINE_VERSION "\"") != std::string::npos);
    REQUIRE(metaText.find("\"write_timing\": null") != std::string::npos);
    REQUIRE(metaText.find("\"engine_self_overhead\": null") != std::string::npos);

    // Re-opening resets sample count and write timing stats
    const auto sessionDir2 = tempDir.path / "session_02";
    REQUIRE(writer.open(sessionDir2));
    REQUIRE(writer.samplesWritten() == 0);
    const auto resetStats = writer.writeTimingStats();
    REQUIRE(resetStats.writeCount == 0);
    REQUIRE(resetStats.totalDurationUs == 0.0);
    REQUIRE(resetStats.maxDurationUs == 0.0);
    writer.close();
}

std::string readFileText(const std::filesystem::path& path) {
    std::ifstream in(path);
    REQUIRE(in.is_open());
    return std::string((std::istreambuf_iterator<char>(in)),
                       std::istreambuf_iterator<char>());
}

std::filesystem::path findSingleSessionDir(const std::filesystem::path& sessionsRoot) {
    std::vector<std::filesystem::path> found;
    if (std::filesystem::exists(sessionsRoot)) {
        for (const auto& entry : std::filesystem::directory_iterator(sessionsRoot)) {
            if (entry.is_directory()) {
                found.push_back(entry.path());
            }
        }
    }
    REQUIRE(found.size() == 1);
    return found.front();
}

std::optional<int> extractJsonIntField(const std::string& jsonText, const std::string& key) {
    const std::string needle = "\"" + key + "\": ";
    const std::size_t pos = jsonText.find(needle);
    if (pos == std::string::npos) {
        return std::nullopt;
    }
    const std::size_t valStart = pos + needle.size();
    return std::stoi(jsonText.substr(valStart));
}

int runBinaryQuiet(const std::vector<std::string>& args) {
    std::vector<char*> argv;
    argv.reserve(args.size() + 1);
    for (const std::string& arg : args) {
        argv.push_back(const_cast<char*>(arg.c_str()));
    }
    argv.push_back(nullptr);

    std::fflush(nullptr);
    const pid_t pid = ::fork();
    REQUIRE(pid >= 0);
    if (pid == 0) {
        const int devNull = ::open("/dev/null", O_WRONLY);
        if (devNull >= 0) {
            ::dup2(devNull, STDOUT_FILENO);
            ::dup2(devNull, STDERR_FILENO);
            ::close(devNull);
        }
        ::execv(argv[0], argv.data());
        ::_exit(127);
    }

    int status = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(pid, &status, 0);
    } while (waited == -1 && errno == EINTR);
    REQUIRE(waited == pid);
    if (WIFEXITED(status)) {
        return WEXITSTATUS(status);
    }
    if (WIFSIGNALED(status)) {
        return 128 + WTERMSIG(status);
    }
    return 1;
}

void testCliParsing() {
    CliOptions options;
    std::string error;

    // Default system-only mode
    const char* argvSystem[] = {"telemetry_engine"};
    REQUIRE(parseCliArgs(1, argvSystem, options, error));
    REQUIRE(options.mode == RunMode::SystemOnly);
    REQUIRE(options.sessionsDir == "sessions");
    REQUIRE(!options.targetPid.has_value());

    // Attach to existing PID with --track-tree
    const char* argvPid[] = {
        "telemetry_engine", "--sessions-dir", "/tmp/custom", "--track-tree", "1234"
    };
    REQUIRE(parseCliArgs(5, argvPid, options, error));
    REQUIRE(options.mode == RunMode::AttachPid);
    REQUIRE(options.trackProcessTree);
    REQUIRE(options.sessionsDir == "/tmp/custom");
    REQUIRE(options.targetPid == 1234);

    // Wrapper command preserving child flags verbatim after `--` (enables tree tracking automatically)
    const char* argvWrap[] = {
        "telemetry_engine", "--sessions-dir=/tmp/wrap", "--", "/bin/sh", "-c", "--help"
    };
    REQUIRE(parseCliArgs(6, argvWrap, options, error));
    REQUIRE(options.mode == RunMode::LaunchCommand);
    REQUIRE(options.trackProcessTree);
    REQUIRE(!options.showHelp);
    REQUIRE(options.sessionsDir == "/tmp/wrap");
    REQUIRE(options.commandArgs.size() == 3);
    REQUIRE(options.commandArgs[0] == "/bin/sh");
    REQUIRE(options.commandArgs[1] == "-c");
    REQUIRE(options.commandArgs[2] == "--help");

    // Help flag
    const char* argvHelp[] = {"telemetry_engine", "--help"};
    REQUIRE(parseCliArgs(2, argvHelp, options, error));
    REQUIRE(options.showHelp);

    // Invalid invocations
    const char* argvEmptyDash[] = {"telemetry_engine", "--"};
    REQUIRE(!parseCliArgs(2, argvEmptyDash, options, error));
    REQUIRE(!error.empty());

    const char* argvEmptyCmd[] = {"telemetry_engine", "--", ""};
    REQUIRE(!parseCliArgs(3, argvEmptyCmd, options, error));

    const char* argvPidAndCmd[] = {"telemetry_engine", "42", "--", "/bin/true"};
    REQUIRE(!parseCliArgs(4, argvPidAndCmd, options, error));

    const char* argvBadPid[] = {"telemetry_engine", "0"};
    REQUIRE(!parseCliArgs(2, argvBadPid, options, error));

    const char* argvUnknownFlag[] = {"telemetry_engine", "--bogus"};
    REQUIRE(!parseCliArgs(2, argvUnknownFlag, options, error));
}

void testChildProcessLifecycle() {
    std::string error;
    int failureCode = 0;

    // Normal zero exit
    {
        ChildProcess proc;
        REQUIRE(proc.spawn({"/bin/true"}, error, failureCode));
        REQUIRE(proc.pid() > 0);
        const auto exitInfo = proc.wait();
        REQUIRE(exitInfo.has_value());
        REQUIRE(exitInfo->exitedNormally);
        REQUIRE(exitInfo->exitCode == 0);
        REQUIRE(exitInfo->wrapperExitCode() == 0);
        REQUIRE(!proc.isActive());
    }

    // Non-zero exit code
    {
        ChildProcess proc;
        REQUIRE(proc.spawn({"/bin/sh", "-c", "exit 42"}, error, failureCode));
        const auto exitInfo = proc.wait();
        REQUIRE(exitInfo.has_value());
        REQUIRE(exitInfo->exitedNormally);
        REQUIRE(exitInfo->exitCode == 42);
        REQUIRE(exitInfo->wrapperExitCode() == 42);
    }

    // Nonexistent executable fails cleanly with 127
    {
        ChildProcess proc;
        REQUIRE(!proc.spawn({"/nonexistent_telemetry_cmd_xyz"}, error, failureCode));
        REQUIRE(failureCode == 127);
        REQUIRE(!error.empty());
        REQUIRE(!proc.isActive());
    }

    // Signal forwarding and clean wait
    {
        ChildProcess proc;
        REQUIRE(proc.spawn({"/bin/sleep", "10"}, error, failureCode));
        REQUIRE(proc.sendSignal(SIGTERM));
        const auto exitInfo = proc.wait();
        REQUIRE(exitInfo.has_value());
        REQUIRE(!exitInfo->exitedNormally);
        REQUIRE(exitInfo->termSignal == SIGTERM);
        REQUIRE(exitInfo->wrapperExitCode() == 128 + SIGTERM);
    }
}

void testWrapperEndToEnd() {
    TempDirGuard tempDir{makeTempTestDir("wrapper_e2e")};

    // 1. Wrapper executes command, captures non-zero exit code, metadata, event, and 14-column CSV
    const auto sessionsNormal = tempDir.path / "sessions_normal";
    const int exitCode7 = runBinaryQuiet({
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsNormal.string(),
        "--",
        "/bin/sh",
        "-c",
        "sleep 0.15; exit 7",
    });
    REQUIRE(exitCode7 == 7);

    const auto sessionDir7 = findSingleSessionDir(sessionsNormal);
    const std::string meta7 = readFileText(sessionDir7 / "metadata.json");
    REQUIRE(meta7.find("\"schema_version\": 1") != std::string::npos);
    REQUIRE(meta7.find("\"launch_mode\": \"wrapper\"") != std::string::npos);
    REQUIRE(meta7.find("\"stop_reason\": \"process_exit\"") != std::string::npos);
    REQUIRE(meta7.find("\"exited\": true") != std::string::npos);
    REQUIRE(meta7.find("\"exit_code\": 7") != std::string::npos);
    REQUIRE(meta7.find("\"exit_signal\": null") != std::string::npos);

    const std::string events7 = readFileText(sessionDir7 / "events.csv");
    REQUIRE(events7.find("timestamp_ms,event,details") != std::string::npos);
    REQUIRE(events7.find("process_exit") != std::string::npos);
    REQUIRE(events7.find("exit_code=7") != std::string::npos);

    std::ifstream samples7(sessionDir7 / "samples.csv");
    std::string header7;
    REQUIRE(static_cast<bool>(std::getline(samples7, header7)));
    REQUIRE(header7 ==
            "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
            "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,vram_used_mb,"
            "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons,cpu_max_core_percent,"
            "swap_used_mb,swap_used_percent");

    // 2. Forwarding SIGTERM to telemetry_engine terminates child cleanly without orphans
    const auto sessionsSignal = tempDir.path / "sessions_signal";
    std::vector<std::string> sigArgs{
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsSignal.string(),
        "--",
        "/bin/sleep",
        "30",
    };
    std::vector<char*> sigArgv;
    for (std::string& s : sigArgs) {
        sigArgv.push_back(const_cast<char*>(s.c_str()));
    }
    sigArgv.push_back(nullptr);

    std::fflush(nullptr);
    const pid_t wrapperPid = ::fork();
    REQUIRE(wrapperPid >= 0);
    if (wrapperPid == 0) {
        const int devNull = ::open("/dev/null", O_WRONLY);
        if (devNull >= 0) {
            ::dup2(devNull, STDOUT_FILENO);
            ::dup2(devNull, STDERR_FILENO);
            ::close(devNull);
        }
        ::execv(sigArgv[0], sigArgv.data());
        ::_exit(127);
    }

    std::optional<int> spawnedChildPid;
    const auto waitMetaDeadline = std::chrono::steady_clock::now() + std::chrono::seconds(5);
    while (std::chrono::steady_clock::now() < waitMetaDeadline && !spawnedChildPid) {
        if (std::filesystem::exists(sessionsSignal)) {
            for (const auto& entry : std::filesystem::directory_iterator(sessionsSignal)) {
                const auto metaPath = entry.path() / "metadata.json";
                if (std::filesystem::is_regular_file(metaPath)) {
                    const std::string text = readFileText(metaPath);
                    spawnedChildPid = extractJsonIntField(text, "pid");
                    break;
                }
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    REQUIRE(spawnedChildPid.has_value());
    std::this_thread::sleep_for(std::chrono::milliseconds(150));

    REQUIRE(::kill(wrapperPid, SIGTERM) == 0);
    int sigStatus = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(wrapperPid, &sigStatus, 0);
    } while (waited == -1 && errno == EINTR);
    REQUIRE(waited == wrapperPid);
    REQUIRE(WIFEXITED(sigStatus));
    REQUIRE(WEXITSTATUS(sigStatus) == 128 + SIGTERM);

    // Child process must be reaped and no longer exist
    errno = 0;
    REQUIRE(::kill(*spawnedChildPid, 0) == -1);
    REQUIRE(errno == ESRCH);

    const auto sessionDirSig = findSingleSessionDir(sessionsSignal);
    const std::string metaSig = readFileText(sessionDirSig / "metadata.json");
    REQUIRE(metaSig.find("\"stop_reason\": \"sigterm\"") != std::string::npos);
    REQUIRE(metaSig.find("\"exit_signal\": 15") != std::string::npos);

    // 3. Invalid empty `--` returns CLI usage error (2)
    REQUIRE(runBinaryQuiet({TELEMETRY_ENGINE_BINARY, "--"}) == 2);

    // 4. Nonexistent command fails with 127 without creating session folder
    const auto sessionsMissing = tempDir.path / "sessions_missing";
    REQUIRE(runBinaryQuiet({
                TELEMETRY_ENGINE_BINARY,
                "--sessions-dir",
                sessionsMissing.string(),
                "--",
                "/nonexistent_binary_for_telemetry_test",
            }) == 127);
    REQUIRE(!std::filesystem::exists(sessionsMissing));
}

void testSelfResourceOverheadMeasurement() {
    const auto snapshot = ProcessMonitor::captureSelfResourceUsage();
    REQUIRE(std::isfinite(snapshot.userCpuMs) && snapshot.userCpuMs >= 0.0);
    REQUIRE(std::isfinite(snapshot.systemCpuMs) && snapshot.systemCpuMs >= 0.0);
    REQUIRE(snapshot.rssMb.has_value() && *snapshot.rssMb > 0.0);
    REQUIRE(snapshot.peakRssMb.has_value() && *snapshot.peakRssMb > 0.0);

    SelfResourceSnapshot start;
    start.userCpuMs = 10.0;
    start.systemCpuMs = 5.0;
    start.rssMb = 12.0;
    start.peakRssMb = 14.0;

    SelfResourceSnapshot end;
    end.userCpuMs = 22.5;
    end.systemCpuMs = 12.5;
    end.rssMb = 13.0;
    end.peakRssMb = 15.0;

    const auto delta = ProcessMonitor::computeSelfResourceDelta(start, end, 1000.0);
    REQUIRE(std::abs(delta.userCpuMs - 12.5) < 1e-6);
    REQUIRE(std::abs(delta.systemCpuMs - 7.5) < 1e-6);
    REQUIRE(std::abs(delta.totalCpuMs - 20.0) < 1e-6);
    REQUIRE(std::abs(delta.cpuPercentOfWall - 2.0) < 1e-6);
    REQUIRE(delta.rssMb.has_value() && std::abs(*delta.rssMb - 13.0) < 1e-6);
    REQUIRE(delta.peakRssMb.has_value() && std::abs(*delta.peakRssMb - 15.0) < 1e-6);

    const auto zeroWall = ProcessMonitor::computeSelfResourceDelta(start, end, 0.0);
    REQUIRE(zeroWall.cpuPercentOfWall == 0.0);
    const auto negWall = ProcessMonitor::computeSelfResourceDelta(start, end, -50.0);
    REQUIRE(negWall.cpuPercentOfWall == 0.0);

    // Verify metadata.json serialization for unset and populated overhead fields (including NaN -> null)
    const TempDirGuard metaTempDir{makeTempTestDir("meta_overhead")};
    SessionMetadata emptyMeta;
    emptyMeta.engineVersion = "0.2.0";
    emptyMeta.sessionId = "s_empty";
    const auto emptyMetaPath = metaTempDir.path / "empty_metadata.json";
    REQUIRE(emptyMeta.writeJson(emptyMetaPath));
    const std::string emptyMetaText = readFileText(emptyMetaPath);
    REQUIRE(emptyMetaText.find("\"write_timing\": null") != std::string::npos);
    REQUIRE(emptyMetaText.find("\"engine_self_overhead\": null") != std::string::npos);

    SessionMetadata filledMeta = emptyMeta;
    filledMeta.sessionId = "s_filled";
    filledMeta.writeTiming = WriteTimingStats{4, 240.4, 60.1, 110.2};
    SelfResourceDelta filledSelf = delta;
    filledSelf.rssMb = std::numeric_limits<double>::quiet_NaN();
    filledMeta.engineSelfOverhead = filledSelf;
    const auto filledMetaPath = metaTempDir.path / "filled_metadata.json";
    REQUIRE(filledMeta.writeJson(filledMetaPath));
    const std::string filledMetaText = readFileText(filledMetaPath);
    REQUIRE(filledMetaText.find("\"write_count\": 4") != std::string::npos);
    REQUIRE(filledMetaText.find("\"total_duration_us\": 240.4") != std::string::npos);
    REQUIRE(filledMetaText.find("\"avg_duration_us\": 60.1") != std::string::npos);
    REQUIRE(filledMetaText.find("\"max_duration_us\": 110.2") != std::string::npos);
    REQUIRE(filledMetaText.find("\"user_cpu_ms\": 12.500") != std::string::npos);
    REQUIRE(filledMetaText.find("\"system_cpu_ms\": 7.500") != std::string::npos);
    REQUIRE(filledMetaText.find("\"total_cpu_ms\": 20.000") != std::string::npos);
    REQUIRE(filledMetaText.find("\"cpu_percent_of_wall\": 2.000") != std::string::npos);
    REQUIRE(filledMetaText.find("\"rss_mb\": null") != std::string::npos);
    REQUIRE(filledMetaText.find("\"peak_rss_mb\": 15.00") != std::string::npos);

    // Verify CLI prints [Main] Engine self-overhead:
    const TempDirGuard tempDir{makeTempTestDir("self_overhead")};
    const auto sessionsDir = tempDir.path / "sessions";
    const auto outputFile = tempDir.path / "stdout.txt";
    std::vector<std::string> args = {
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsDir.string(),
        "--",
        "/bin/sh",
        "-c",
        "exit 0",
    };
    std::vector<char*> argv;
    argv.reserve(args.size() + 1);
    for (auto& arg : args) {
        argv.push_back(arg.data());
    }
    argv.push_back(nullptr);

    const pid_t pid = ::fork();
    REQUIRE(pid >= 0);
    if (pid == 0) {
        std::error_code ec;
        std::filesystem::create_directories(tempDir.path, ec);
        const int fd = ::open(outputFile.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
        if (fd >= 0) {
            ::dup2(fd, STDOUT_FILENO);
            ::dup2(fd, STDERR_FILENO);
            ::close(fd);
        }
        ::execv(argv[0], argv.data());
        ::_exit(127);
    }

    int status = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(pid, &status, 0);
    } while (waited == -1 && errno == EINTR);
    REQUIRE(waited == pid);
    REQUIRE(WIFEXITED(status));
    REQUIRE(WEXITSTATUS(status) == 0);

    const std::string stdoutText = readFileText(outputFile);
    REQUIRE(stdoutText.find("[Main] Engine self-overhead: CPU ") != std::string::npos);
    REQUIRE(stdoutText.find("RSS ") != std::string::npos);
    REQUIRE(stdoutText.find("peak RSS ") != std::string::npos);

    const auto sessionDir = findSingleSessionDir(sessionsDir);
    const std::string metaText = readFileText(sessionDir / "metadata.json");
    REQUIRE(metaText.find("\"write_timing\": {") != std::string::npos);
    REQUIRE(metaText.find("\"write_count\":") != std::string::npos);
    REQUIRE(metaText.find("\"avg_duration_us\":") != std::string::npos);
    REQUIRE(metaText.find("\"max_duration_us\":") != std::string::npos);
    REQUIRE(metaText.find("\"engine_self_overhead\": {") != std::string::npos);
    REQUIRE(metaText.find("\"total_cpu_ms\":") != std::string::npos);
    REQUIRE(metaText.find("\"cpu_percent_of_wall\":") != std::string::npos);
    REQUIRE(metaText.find("\"rss_mb\":") != std::string::npos);
    REQUIRE(metaText.find("\"peak_rss_mb\":") != std::string::npos);
}

void writeTextFile(const std::filesystem::path& path, const std::string& content) {
    std::error_code ec;
    std::filesystem::create_directories(path.parent_path(), ec);
    std::ofstream out(path, std::ios::trunc);
    REQUIRE(out.is_open());
    out << content;
    out.flush();
    REQUIRE(out.good());
}

void testCpuMonitorPerCoreAndAmdK10temp() {
    const TempDirGuard tempDir{makeTempTestDir("cpu_k10temp")};
    const auto procStatPath = tempDir.path / "proc_stat";
    const auto hwmonBase = tempDir.path / "hwmon";

    // Snapshot 1: baseline counters
    writeTextFile(
        procStatPath,
        "cpu  1000 0 0 3000 0 0 0 0 0 0\n"
        "cpu0 250 0 0 750 0 0 0 0 0 0\n"
        "cpu1 250 0 0 750 0 0 0 0 0 0\n"
        "cpu2 250 0 0 750 0 0 0 0 0 0\n"
        "cpu3 250 0 0 750 0 0 0 0 0 0\n"
        "intr 12345 0 0\n");

    // 1. AMD k10temp with Tctl (75.0 C) and Tdie (68.5 C) -> prefers Tdie
    const auto k10Dir = hwmonBase / "hwmon2";
    writeTextFile(k10Dir / "name", "k10temp\n");
    writeTextFile(k10Dir / "temp1_label", "Tctl\n");
    writeTextFile(k10Dir / "temp1_input", "75000\n");
    writeTextFile(k10Dir / "temp2_label", "Tdie\n");
    writeTextFile(k10Dir / "temp2_input", "68500\n");
    // Unrelated NVMe hwmon sensor ignored
    writeTextFile(hwmonBase / "hwmon0" / "name", "nvme\n");
    writeTextFile(hwmonBase / "hwmon0" / "temp1_input", "42000\n");

    CPUMonitor amdMonitor(procStatPath, hwmonBase);
    REQUIRE(amdMonitor.initialize());
    REQUIRE(amdMonitor.tempSensorDriver().has_value());
    REQUIRE(*amdMonitor.tempSensorDriver() == "k10temp");
    const auto amdTemp = amdMonitor.getPackageTemperature();
    REQUIRE(amdTemp.has_value());
    REQUIRE(std::abs(*amdTemp - 68.5) < 1e-6);

    // First usage sample returns N/D (nullopt)
    const auto firstUsage = amdMonitor.getUsageMetrics();
    REQUIRE(!firstUsage.totalUsagePercent.has_value());
    REQUIRE(!firstUsage.maxCoreUsagePercent.has_value());
    REQUIRE(firstUsage.perCoreUsagePercent.empty());

    // Snapshot 2: cpu0=95%, cpu1=10%, cpu2=20%, cpu3=35% -> aggregate=40%, maxCore=95%
    writeTextFile(
        procStatPath,
        "cpu  1160 0 0 3240 0 0 0 0 0 0\n"
        "cpu0 345 0 0 755 0 0 0 0 0 0\n"
        "cpu1 260 0 0 840 0 0 0 0 0 0\n"
        "cpu2 270 0 0 830 0 0 0 0 0 0\n"
        "cpu3 285 0 0 815 0 0 0 0 0 0\n"
        "intr 22345 0 0\n");

    const auto secondUsage = amdMonitor.getUsageMetrics();
    REQUIRE(secondUsage.totalUsagePercent.has_value());
    REQUIRE(std::abs(*secondUsage.totalUsagePercent - 40.0) < 1e-6);
    REQUIRE(secondUsage.maxCoreUsagePercent.has_value());
    REQUIRE(std::abs(*secondUsage.maxCoreUsagePercent - 95.0) < 1e-6);
    REQUIRE(secondUsage.perCoreUsagePercent.size() == 4);
    REQUIRE(std::abs(secondUsage.perCoreUsagePercent[0] - 95.0) < 1e-6);
    REQUIRE(std::abs(secondUsage.perCoreUsagePercent[1] - 10.0) < 1e-6);
    REQUIRE(std::abs(secondUsage.perCoreUsagePercent[2] - 20.0) < 1e-6);
    REQUIRE(std::abs(secondUsage.perCoreUsagePercent[3] - 35.0) < 1e-6);

    // reset() clears history back to N/D on next read
    amdMonitor.reset();
    const auto postReset = amdMonitor.getUsageMetrics();
    REQUIRE(!postReset.totalUsagePercent.has_value());
    REQUIRE(!postReset.maxCoreUsagePercent.has_value());

    // 2. AMD k10temp without Tdie falls back cleanly to Tctl
    const auto hwmonTctlOnly = tempDir.path / "hwmon_tctl";
    writeTextFile(hwmonTctlOnly / "hwmon1" / "name", "k10temp\n");
    writeTextFile(hwmonTctlOnly / "hwmon1" / "temp1_label", "Tctl\n");
    writeTextFile(hwmonTctlOnly / "hwmon1" / "temp1_input", "71250\n");
    CPUMonitor tctlMonitor(procStatPath, hwmonTctlOnly);
    REQUIRE(tctlMonitor.initialize());
    const auto tctlTemp = tctlMonitor.getPackageTemperature();
    REQUIRE(tctlTemp.has_value() && std::abs(*tctlTemp - 71.25) < 1e-6);

    // 3. Missing hwmon directory still initializes /proc/stat cleanly with nullopt temperature
    CPUMonitor noTempMonitor(procStatPath, tempDir.path / "nonexistent_hwmon");
    REQUIRE(noTempMonitor.initialize());
    REQUIRE(!noTempMonitor.tempSensorDriver().has_value());
    REQUIRE(!noTempMonitor.getPackageTemperature().has_value());
}

void writeFakeProcEntry(const std::filesystem::path& procRoot,
                        int pid,
                        const std::string& comm,
                        char state,
                        int ppid,
                        uint32_t threads,
                        uint64_t rssKb,
                        const std::string& cmdline = "") {
    const auto pidDir = procRoot / std::to_string(pid);
    writeTextFile(
        pidDir / "stat",
        std::to_string(pid) + " (" + comm + ") " + state + " " + std::to_string(ppid) + " 100 100 0 -1 0\n");
    writeTextFile(
        pidDir / "status",
        "Name:\t" + comm + "\n"
        "State:\t" + state + " (sleeping)\n"
        "Threads:\t" + std::to_string(threads) + "\n"
        "VmRSS:\t" + std::to_string(rssKb) + " kB\n");
    if (!cmdline.empty()) {
        std::ofstream out(pidDir / "cmdline", std::ios::binary | std::ios::trunc);
        REQUIRE(out.is_open());
        out.write(cmdline.data(), static_cast<std::streamsize>(cmdline.size()));
    }
}

void testProcessMonitorTreeSynthetic() {
    const TempDirGuard tempDir{makeTempTestDir("proc_tree_synthetic")};
    const auto procRoot = tempDir.path / "proc";

    // Tree rooted at 101: reaper -> proton -> Game (Main) + wineserver + zombie
    writeFakeProcEntry(procRoot, 101, "reaper", 'S', 1, 1, 2000);
    writeFakeProcEntry(procRoot, 102, "proton", 'S', 101, 2, 18000);
    const std::string gameCmd = std::string("S:\\Games\\SampleGame.exe") + '\0' + "-skipPatcherCheck" + '\0';
    writeFakeProcEntry(procRoot, 103, "Game (Main)", 'R', 102, 40, 500000, gameCmd);
    writeFakeProcEntry(procRoot, 104, "wineserver", 'S', 102, 3, 60000);
    writeFakeProcEntry(procRoot, 105, "helper_dead", 'Z', 102, 1, 0);
    // Unrelated process outside the tree
    writeFakeProcEntry(procRoot, 999, "unrelated", 'S', 1, 10, 999999);

    ProcessMonitor monitor(procRoot);
    const auto tree = monitor.getTreeMetrics(101, 100);
    REQUIRE(tree.has_value());
    REQUIRE(tree->processCount == 4);
    REQUIRE(tree->totalThreads == 46);
    REQUIRE(tree->totalRssKb.has_value() && *tree->totalRssKb == 580000);
    REQUIRE(tree->primaryPid == 103);
    REQUIRE(tree->primaryName == "SampleGame.exe");
    REQUIRE(tree->primaryRssKb.has_value() && *tree->primaryRssKb == 500000);

    // Simulate fork-and-exit launcher: 101 vanishes, 103 is reparented to subreaper 100
    std::error_code ec;
    std::filesystem::remove_all(procRoot / "101", ec);
    writeFakeProcEntry(procRoot, 103, "Game (Main)", 'R', 100, 40, 510000, gameCmd);
    const auto reparented = monitor.getTreeMetrics(101, 100);
    REQUIRE(reparented.has_value());
    REQUIRE(reparented->processCount == 1);
    REQUIRE(reparented->primaryPid == 103);
    REQUIRE(reparented->primaryName == "SampleGame.exe");

    // Nonexistent tree returns nullopt
    REQUIRE(!monitor.getTreeMetrics(55555, 0).has_value());
    REQUIRE(ProcessMonitor::isWrapperProcessName("reaper"));
    REQUIRE(ProcessMonitor::isWrapperProcessName("wineserver"));
    REQUIRE(ProcessMonitor::isWrapperProcessName("wine64-preloader"));
    REQUIRE(!ProcessMonitor::isWrapperProcessName("SampleGame.exe"));
}

void testWrapperProcessTreeEndToEnd() {
    TempDirGuard tempDir{makeTempTestDir("wrapper_tree_e2e")};

    // A. Multi-process tree aggregates peak_process_count and selects primary non-wrapper child
    const auto sessionsTree = tempDir.path / "sessions_tree";
    const int rcA = runBinaryQuiet({
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsTree.string(),
        "--",
        "/bin/sh",
        "-c",
        "sleep 0.45 & sleep 0.45 & wait",
    });
    REQUIRE(rcA == 0);

    const auto dirA = findSingleSessionDir(sessionsTree);
    const std::string metaA = readFileText(dirA / "metadata.json");
    REQUIRE(metaA.find("\"process_tree\": true") != std::string::npos);
    const auto peakA = extractJsonIntField(metaA, "peak_process_count");
    REQUIRE(peakA.has_value() && *peakA >= 2);
    REQUIRE(metaA.find("\"primary_process_name\": \"sleep\"") != std::string::npos);

    std::ifstream samplesA(dirA / "samples.csv");
    std::string headerA;
    REQUIRE(static_cast<bool>(std::getline(samplesA, headerA)));
    REQUIRE(headerA ==
            "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,"
            "process_threads,process_rss_mb,gpu_usage_percent,gpu_temp_celsius,vram_used_mb,"
            "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons,cpu_max_core_percent,"
            "swap_used_mb,swap_used_percent");

    // B. Fork-and-exit launcher via PR_SET_CHILD_SUBREAPER keeps tracking reparented grandchild
    const auto sessionsFork = tempDir.path / "sessions_fork";
    const int rcB = runBinaryQuiet({
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsFork.string(),
        "--",
        "/bin/sh",
        "-c",
        "sleep 0.55 >/dev/null 2>&1 & exit 0",
    });
    REQUIRE(rcB == 0);

    const auto dirB = findSingleSessionDir(sessionsFork);
    const std::string metaB = readFileText(dirB / "metadata.json");
    const auto durB = extractJsonIntField(metaB, "duration_ms");
    REQUIRE(durB.has_value() && *durB >= 450);

    // C. SIGTERM terminates nested tree with zero orphaned grandchildren
    const auto sessionsSig = tempDir.path / "sessions_sig";
    const auto pidFile = tempDir.path / "grandchild.pid";
    std::vector<std::string> sigArgs{
        TELEMETRY_ENGINE_BINARY,
        "--sessions-dir",
        sessionsSig.string(),
        "--",
        "/bin/sh",
        "-c",
        "sleep 30 & echo $! > \"" + pidFile.string() + "\"; wait",
    };
    std::vector<char*> sigArgv;
    for (std::string& s : sigArgs) {
        sigArgv.push_back(const_cast<char*>(s.c_str()));
    }
    sigArgv.push_back(nullptr);

    std::fflush(nullptr);
    const pid_t wrapperPid = ::fork();
    REQUIRE(wrapperPid >= 0);
    if (wrapperPid == 0) {
        const int devNull = ::open("/dev/null", O_WRONLY);
        if (devNull >= 0) {
            ::dup2(devNull, STDOUT_FILENO);
            ::dup2(devNull, STDERR_FILENO);
            ::close(devNull);
        }
        ::execv(sigArgv[0], sigArgv.data());
        ::_exit(127);
    }

    std::optional<int> grandchildPid;
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(5);
    while (std::chrono::steady_clock::now() < deadline && !grandchildPid) {
        if (std::filesystem::is_regular_file(pidFile)) {
            const std::string text = readFileText(pidFile);
            try {
                const int parsed = std::stoi(text);
                if (parsed > 0) {
                    grandchildPid = parsed;
                }
            } catch (...) {
            }
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    REQUIRE(grandchildPid.has_value());
    std::this_thread::sleep_for(std::chrono::milliseconds(150));

    REQUIRE(::kill(wrapperPid, SIGTERM) == 0);
    int sigStatus = 0;
    pid_t waited = -1;
    do {
        waited = ::waitpid(wrapperPid, &sigStatus, 0);
    } while (waited == -1 && errno == EINTR);
    REQUIRE(waited == wrapperPid);
    REQUIRE(WIFEXITED(sigStatus));
    REQUIRE(WEXITSTATUS(sigStatus) == 128 + SIGTERM);

    // Wait briefly in case grandchild exit is still settling in kernel
    bool grandchildDead = false;
    const auto deadDeadline = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    while (std::chrono::steady_clock::now() < deadDeadline) {
        errno = 0;
        if (::kill(*grandchildPid, 0) == -1 && errno == ESRCH) {
            grandchildDead = true;
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    REQUIRE(grandchildDead);
}

void testSysfsGpuMonitorAmdAndIntel() {
    const TempDirGuard tempDir{makeTempTestDir("sysfs_gpu_amd_intel")};

    // 1. Discrete AMD amdgpu synthetic tree (prefers edge temp over junction, parses DPM * clock fallback)
    const auto amdDrm = tempDir.path / "drm_amd";
    const auto amdMod = tempDir.path / "mod_amd";
    const auto amdCard = amdDrm / "card0";
    const auto amdDev = amdCard / "device";
    const auto amdHwmon = amdDev / "hwmon" / "hwmon3";

    writeTextFile(amdDev / "vendor", "0x1002\n");
    writeTextFile(amdDev / "device", "0x73df\n");
    writeTextFile(amdDev / "product_name", "Radeon RX Synthetic\n");
    writeTextFile(amdDev / "uevent", "DRIVER=amdgpu\n");
    writeTextFile(amdMod / "amdgpu" / "version", "6.10.5\n");
    writeTextFile(amdDev / "gpu_busy_percent", "88\n");
    constexpr std::uint64_t k8GiB = 8ULL * 1024ULL * 1024ULL * 1024ULL;
    constexpr std::uint64_t k2GiB = 2ULL * 1024ULL * 1024ULL * 1024ULL;
    writeTextFile(amdDev / "mem_info_vram_total", std::to_string(k8GiB) + "\n");
    writeTextFile(amdDev / "mem_info_vram_used", std::to_string(k2GiB) + "\n");
    writeTextFile(
        amdDev / "pp_dpm_sclk",
        "0: 500Mhz \n"
        "1: 2150Mhz *\n"
        "2: 2450Mhz \n");
    writeTextFile(amdHwmon / "temp1_label", "junction\n");
    writeTextFile(amdHwmon / "temp1_input", "96000\n");
    writeTextFile(amdHwmon / "temp2_label", "edge\n");
    writeTextFile(amdHwmon / "temp2_input", "74500\n");
    writeTextFile(amdHwmon / "power1_average", "145000000\n");
    // Connector dir must be ignored
    writeTextFile(amdDrm / "card0-DP-1" / "status", "connected\n");

    SysfsGpuMonitor amdMon(amdDrm, SysfsGpuVendorFilter::Any, "", amdMod);
    REQUIRE(amdMon.initialize());
    REQUIRE(amdMon.selectedCardName() == "card0");
    const auto amdInfo = amdMon.getDeviceInfo();
    REQUIRE(amdInfo.has_value());
    REQUIRE(amdInfo->vendor == "amd");
    REQUIRE(amdInfo->name.has_value() && *amdInfo->name == "Radeon RX Synthetic");
    REQUIRE(amdInfo->driverVersion.has_value() && *amdInfo->driverVersion == "6.10.5");
    REQUIRE(amdInfo->vramTotalMb.has_value() && std::abs(*amdInfo->vramTotalMb - 8192.0) < 1e-6);

    const auto amdMetrics = amdMon.getMetrics();
    REQUIRE(amdMetrics.has_value());
    REQUIRE(amdMetrics->usagePercentage.has_value() && std::abs(*amdMetrics->usagePercentage - 88.0) < 1e-6);
    REQUIRE(amdMetrics->temperatureCelsius.has_value() && std::abs(*amdMetrics->temperatureCelsius - 74.5) < 1e-6);
    REQUIRE(amdMetrics->vramUsedMb.has_value() && std::abs(*amdMetrics->vramUsedMb - 2048.0) < 1e-6);
    REQUIRE(amdMetrics->vramUsagePercentage.has_value() && std::abs(*amdMetrics->vramUsagePercentage - 25.0) < 1e-6);
    REQUIRE(amdMetrics->powerWatts.has_value() && std::abs(*amdMetrics->powerWatts - 145.0) < 1e-6);
    REQUIRE(amdMetrics->clockMhz.has_value() && *amdMetrics->clockMhz == 2150u);
    REQUIRE(!amdMetrics->throttleReasons.has_value());

    // hwmon freq1_input (sclk in Hz) takes priority over pp_dpm_sclk when present
    writeTextFile(amdHwmon / "freq1_label", "sclk\n");
    writeTextFile(amdHwmon / "freq1_input", "2225000000\n");
    const auto amdMetricsFreq = amdMon.getMetrics();
    REQUIRE(amdMetricsFreq.has_value() && amdMetricsFreq->clockMhz.has_value() &&
            *amdMetricsFreq->clockMhz == 2225u);

    // 2. Discrete Intel xe / Arc synthetic tree with RC6 idle residency & energy1_input deltas
    const auto intelDrm = tempDir.path / "drm_intel";
    const auto intelCard = intelDrm / "card1";
    const auto intelDev = intelCard / "device";
    const auto intelHwmon = intelDev / "hwmon" / "hwmon0";

    writeTextFile(intelDev / "vendor", "0x8086\n");
    writeTextFile(intelDev / "device", "0x56a0\n");
    writeTextFile(intelDev / "uevent", "DRIVER=xe\n");
    writeTextFile(intelDev / "tile0" / "gt0" / "freq0" / "act_freq", "2400\n");
    writeTextFile(intelDev / "tile0" / "gt0" / "gtidle" / "idle_residency_ms", "1000\n");
    writeTextFile(intelHwmon / "temp1_label", "pkg\n");
    writeTextFile(intelHwmon / "temp1_input", "66000\n");
    writeTextFile(intelHwmon / "energy1_input", "10000000\n");

    auto fakeNow = std::chrono::steady_clock::time_point{std::chrono::seconds(100)};
    SysfsGpuMonitor intelMon(
        intelDrm,
        SysfsGpuVendorFilter::IntelOnly,
        "",
        tempDir.path / "no_mod",
        [&fakeNow]() { return fakeNow; });
    REQUIRE(intelMon.initialize());
    const auto intelInfo = intelMon.getDeviceInfo();
    REQUIRE(intelInfo.has_value());
    REQUIRE(intelInfo->vendor == "intel");
    REQUIRE(intelInfo->name.has_value() && *intelInfo->name == "Intel GPU [8086:56a0]");
    REQUIRE(intelInfo->driverVersion.has_value() && *intelInfo->driverVersion == "xe (in-kernel)");
    REQUIRE(!intelInfo->vramTotalMb.has_value());

    // Sample 1 establishes RC6 & energy baselines -> usage & power are nullopt (N/D)
    const auto intelSample1 = intelMon.getMetrics();
    REQUIRE(intelSample1.has_value());
    REQUIRE(!intelSample1->usagePercentage.has_value());
    REQUIRE(!intelSample1->powerWatts.has_value());
    REQUIRE(intelSample1->temperatureCelsius.has_value() && std::abs(*intelSample1->temperatureCelsius - 66.0) < 1e-6);
    REQUIRE(intelSample1->clockMhz.has_value() && *intelSample1->clockMhz == 2400u);
    REQUIRE(!intelSample1->vramUsedMb.has_value());
    REQUIRE(!intelSample1->throttleReasons.has_value());

    // Advance 1000 ms wall time: 250 ms idle -> 75.0% active; +45,000,000 uJ -> 45.0 W
    fakeNow += std::chrono::milliseconds(1000);
    writeTextFile(intelDev / "tile0" / "gt0" / "gtidle" / "idle_residency_ms", "1250\n");
    writeTextFile(intelHwmon / "energy1_input", "55000000\n");
    const auto intelSample2 = intelMon.getMetrics();
    REQUIRE(intelSample2.has_value());
    REQUIRE(intelSample2->usagePercentage.has_value() && std::abs(*intelSample2->usagePercentage - 75.0) < 1e-6);
    REQUIRE(intelSample2->powerWatts.has_value() && std::abs(*intelSample2->powerWatts - 45.0) < 1e-6);

    // reset() clears delta baselines back to N/D on first read
    intelMon.reset();
    const auto intelAfterReset = intelMon.getMetrics();
    REQUIRE(intelAfterReset.has_value());
    REQUIRE(!intelAfterReset->usagePercentage.has_value());
    REQUIRE(!intelAfterReset->powerWatts.has_value());

    // 3. Multi-card priority: integrated Intel card0 (no VRAM) + discrete AMD card1 (8 GiB VRAM) -> picks card1
    const auto mixedDrm = tempDir.path / "drm_mixed";
    writeTextFile(mixedDrm / "card0" / "device" / "vendor", "0x8086\n");
    writeTextFile(mixedDrm / "card0" / "device" / "device", "0x468b\n");
    writeTextFile(mixedDrm / "card1" / "device" / "vendor", "0x1002\n");
    writeTextFile(mixedDrm / "card1" / "device" / "device", "0x73df\n");
    writeTextFile(mixedDrm / "card1" / "device" / "mem_info_vram_total", std::to_string(k8GiB) + "\n");
    writeTextFile(mixedDrm / "card1" / "device" / "gpu_busy_percent", "42\n");

    SysfsGpuMonitor mixedMon(mixedDrm, SysfsGpuVendorFilter::Any);
    REQUIRE(mixedMon.initialize());
    REQUIRE(mixedMon.selectedCardName() == "card1");
    REQUIRE(mixedMon.getDeviceInfo()->vendor == "amd");

    // Verify TelemetryEngine accepts injected SysfsGpuMonitor end-to-end
    TelemetryEngine injectedEngine(
        std::chrono::milliseconds(20),
        16,
        std::make_unique<SysfsGpuMonitor>(mixedDrm, SysfsGpuVendorFilter::Any));
    REQUIRE(injectedEngine.initialize());
    REQUIRE(injectedEngine.getGpuInfo().has_value());
    REQUIRE(injectedEngine.getGpuInfo()->vendor == "amd");
    injectedEngine.start();
    std::this_thread::sleep_for(std::chrono::milliseconds(55));
    injectedEngine.stop();
    const auto engineSamples = injectedEngine.getSamples();
    REQUIRE(!engineSamples.empty());
    REQUIRE(engineSamples.front().gpuUsagePercentage.has_value());
    REQUIRE(std::abs(*engineSamples.front().gpuUsagePercentage - 42.0) < 1e-6);

    // 4. NVIDIA-only or missing drmRoot returns false cleanly
    const auto nvidiaOnlyDrm = tempDir.path / "drm_nvidia_only";
    writeTextFile(nvidiaOnlyDrm / "card0" / "device" / "vendor", "0x10de\n");
    SysfsGpuMonitor noneMon(nvidiaOnlyDrm, SysfsGpuVendorFilter::Any);
    REQUIRE(!noneMon.initialize());
    REQUIRE(!noneMon.getDeviceInfo().has_value());
}

void testMemorySwapAndDisplayDetection() {
    const TempDirGuard tempDir{makeTempTestDir("mem_swap_display")};

    // 1. MemoryMonitor swap math: active swap, zero swap (SwapTotal=0 -> percentage nullopt), missing swap
    const auto memWithSwap = tempDir.path / "meminfo_swap";
    writeTextFile(
        memWithSwap,
        "MemTotal:       16777216 kB\n"
        "MemFree:         2097152 kB\n"
        "MemAvailable:    4194304 kB\n"
        "SwapTotal:       8388608 kB\n"
        "SwapFree:        6291456 kB\n");
    MemoryMonitor monSwap(memWithSwap);
    const auto m1 = monSwap.getMetrics();
    REQUIRE(m1.has_value());
    REQUIRE(m1->hasSwapInfo);
    REQUIRE(m1->totalSwapKb == 8388608ULL);
    REQUIRE(m1->usedSwapKb == 2097152ULL);
    REQUIRE(m1->swapUsagePercentage.has_value());
    REQUIRE(std::abs(*m1->swapUsagePercentage - 25.0) < 1e-6);

    const auto memZeroSwap = tempDir.path / "meminfo_zero_swap";
    writeTextFile(
        memZeroSwap,
        "MemTotal:       16777216 kB\n"
        "MemAvailable:    8388608 kB\n"
        "SwapTotal:             0 kB\n"
        "SwapFree:              0 kB\n");
    MemoryMonitor monZero(memZeroSwap);
    const auto m2 = monZero.getMetrics();
    REQUIRE(m2.has_value());
    REQUIRE(m2->hasSwapInfo);
    REQUIRE(m2->usedSwapKb == 0ULL);
    REQUIRE(!m2->swapUsagePercentage.has_value());

    const auto memNoSwapLines = tempDir.path / "meminfo_no_swap";
    writeTextFile(
        memNoSwapLines,
        "MemTotal:       16777216 kB\n"
        "MemAvailable:    8388608 kB\n");
    MemoryMonitor monMissing(memNoSwapLines);
    const auto m3 = monMissing.getMetrics();
    REQUIRE(m3.has_value());
    REQUIRE(!m3->hasSwapInfo);
    REQUIRE(!m3->swapUsagePercentage.has_value());

    // 2. DRM connector + 256-byte EDID (Base DTD 2560x1440@60Hz + DisplayID Type VII 2560x1440@165Hz)
    const auto drmRoot = tempDir.path / "drm";
    const auto dpConn = drmRoot / "card0-DP-1";
    writeTextFile(dpConn / "status", "connected\n");
    writeTextFile(dpConn / "enabled", "enabled\n");
    writeTextFile(dpConn / "modes", "2560x1440\n1920x1080\n");
    // Disconnected HDMI must be ignored
    writeTextFile(drmRoot / "card0-HDMI-A-1" / "status", "disconnected\n");

    std::vector<std::uint8_t> edid(256, 0);
    // EDID 1.4 magic header
    edid[0] = 0x00;
    for (int i = 1; i <= 6; ++i) {
        edid[static_cast<std::size_t>(i)] = 0xFF;
    }
    edid[7] = 0x00;
    // Base DTD @ 54: 2560x1440 @ ~60.00 Hz (pclk=24170 * 10kHz, ha=2560, hb=160, va=1440, vb=41)
    const unsigned int basePclk = 24170u;
    edid[54] = static_cast<std::uint8_t>(basePclk & 0xFFu);
    edid[55] = static_cast<std::uint8_t>((basePclk >> 8u) & 0xFFu);
    edid[56] = 0x00;
    edid[57] = 0xA0;
    edid[58] = 0xA0;
    edid[59] = 0xA0;
    edid[60] = 0x29;
    edid[61] = 0x50;

    // DisplayID extension @ 128: Type VII (0x22) 2560x1440 @ exact 165.00 Hz
    edid[128] = 0x70;
    edid[129] = 23;
    edid[133] = 0x22;
    edid[134] = 0x00;
    edid[135] = 20;
    const std::uint32_t dispPclkMinus1 = 673199u;  // 673,200 kHz / (2720 * 1500) = 165.00 Hz
    edid[136] = static_cast<std::uint8_t>(dispPclkMinus1 & 0xFFu);
    edid[137] = static_cast<std::uint8_t>((dispPclkMinus1 >> 8u) & 0xFFu);
    edid[138] = static_cast<std::uint8_t>((dispPclkMinus1 >> 16u) & 0xFFu);
    const unsigned int haMinus1 = 2559u;
    const unsigned int hbMinus1 = 159u;
    const unsigned int vaMinus1 = 1439u;
    const unsigned int vbMinus1 = 59u;
    edid[140] = static_cast<std::uint8_t>(haMinus1 & 0xFFu);
    edid[141] = static_cast<std::uint8_t>((haMinus1 >> 8u) & 0xFFu);
    edid[142] = static_cast<std::uint8_t>(hbMinus1 & 0xFFu);
    edid[143] = static_cast<std::uint8_t>((hbMinus1 >> 8u) & 0xFFu);
    edid[148] = static_cast<std::uint8_t>(vaMinus1 & 0xFFu);
    edid[149] = static_cast<std::uint8_t>((vaMinus1 >> 8u) & 0xFFu);
    edid[150] = static_cast<std::uint8_t>(vbMinus1 & 0xFFu);
    edid[151] = static_cast<std::uint8_t>((vbMinus1 >> 8u) & 0xFFu);

    {
        std::ofstream edidOut(dpConn / "edid", std::ios::binary | std::ios::trunc);
        REQUIRE(edidOut.is_open());
        edidOut.write(reinterpret_cast<const char*>(edid.data()),
                      static_cast<std::streamsize>(edid.size()));
    }

    const auto disp = SessionMetadata::detectPrimaryDisplay(drmRoot);
    REQUIRE(disp.has_value());
    REQUIRE(disp->connector == "DP-1");
    REQUIRE(disp->resolution.has_value() && *disp->resolution == "2560x1440");
    REQUIRE(disp->maxRefreshHz.has_value() && std::abs(*disp->maxRefreshHz - 165.0) < 1e-2);

    SessionMetadata meta;
    meta.engineVersion = TELEMETRY_ENGINE_VERSION;
    meta.sessionId = "s_disp";
    meta.system = SessionMetadata::collectSystemInfo(drmRoot, memWithSwap);
    REQUIRE(meta.system.swapTotalMb.has_value() && *meta.system.swapTotalMb == 8192ULL);
    REQUIRE(meta.system.display.has_value());
    const auto metaPath = tempDir.path / "meta_disp.json";
    REQUIRE(meta.writeJson(metaPath));
    const std::string metaJson = readFileText(metaPath);
    REQUIRE(metaJson.find("\"swap_total_mb\": 8192") != std::string::npos);
    REQUIRE(metaJson.find("\"connector\": \"DP-1\"") != std::string::npos);
    REQUIRE(metaJson.find("\"resolution\": \"2560x1440\"") != std::string::npos);
    REQUIRE(metaJson.find("\"max_refresh_hz\": 165.00") != std::string::npos);
}

void testEdidParserRejectsTruncatedAndCorruptBuffers() {
    const TempDirGuard tempDir{makeTempTestDir("edid_corrupt")};

    auto makeDrmCase = [&](const std::string& name,
                           const std::string& connector,
                           const std::vector<std::uint8_t>& edidBytes,
                           const std::string& modesText = "1920x1080\n") {
        const auto root = tempDir.path / name;
        const auto connDir = root / connector;
        writeTextFile(connDir / "status", "connected\n");
        writeTextFile(connDir / "enabled", "enabled\n");
        writeTextFile(connDir / "modes", modesText);
        std::ofstream out(connDir / "edid", std::ios::binary | std::ios::trunc);
        REQUIRE(out.is_open());
        if (!edidBytes.empty()) {
            out.write(reinterpret_cast<const char*>(edidBytes.data()),
                      static_cast<std::streamsize>(edidBytes.size()));
        }
        return root;
    };

    auto makeBaseEdid1080p60 = [](std::size_t size) {
        std::vector<std::uint8_t> edid(size, 0);
        if (size >= 8) {
            edid[0] = 0x00;
            for (std::size_t i = 1; i <= 6; ++i) {
                edid[i] = 0xFF;
            }
            edid[7] = 0x00;
        }
        if (size >= 62) {
            // Base DTD @ 54: 1920x1080 @ 60.00 Hz (pclk=14850*10kHz, h=1920+280, v=1080+45)
            const unsigned int pclk = 14850u;
            edid[54] = static_cast<std::uint8_t>(pclk & 0xFFu);
            edid[55] = static_cast<std::uint8_t>((pclk >> 8u) & 0xFFu);
            edid[56] = 0x80;
            edid[57] = 0x18;
            edid[58] = 0x71;
            edid[59] = 0x38;
            edid[60] = 0x2D;
            edid[61] = 0x40;
        }
        return edid;
    };

    // 1. Empty EDID (0 bytes)
    {
        const auto root = makeDrmCase("case1_empty", "card0-DP-1", {});
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(disp->resolution.has_value() && *disp->resolution == "1920x1080");
        REQUIRE(!disp->maxRefreshHz.has_value());
    }

    // 2. Truncated base EDID (127 bytes, valid magic)
    {
        const auto edid = makeBaseEdid1080p60(127);
        const auto root = makeDrmCase("case2_127b", "card1-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(disp->resolution.has_value() && *disp->resolution == "1920x1080");
        REQUIRE(!disp->maxRefreshHz.has_value());
    }

    // 3. Corrupt magic header (128 bytes, valid DTD@54)
    {
        auto edid = makeBaseEdid1080p60(128);
        edid[0] = 0x01;
        const auto root = makeDrmCase("case3_bad_magic", "card2-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(!disp->maxRefreshHz.has_value());
    }

    // 4. Valid base 1920x1080@60 + truncated extension (128 + 60 bytes)
    {
        auto edid = makeBaseEdid1080p60(128 + 60);
        edid[128] = 0x70;
        edid[129] = 50;
        const auto root = makeDrmCase("case4_trunc_ext", "card3-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(disp->maxRefreshHz.has_value() && std::abs(*disp->maxRefreshHz - 60.0) < 1e-2);
    }

    // 5. DisplayID extension declaring overflowing sectionBytes and dataLen
    {
        auto edid = makeBaseEdid1080p60(256);
        edid[128] = 0x70;
        edid[129] = 0xFF;
        edid[133] = 0x22;
        edid[134] = 0x00;
        edid[135] = 0xFF;
        const auto root = makeDrmCase("case5_displayid_overflow", "card4-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(disp->maxRefreshHz.has_value() && std::abs(*disp->maxRefreshHz - 60.0) < 1e-2);
    }

    // 6. CTA-861 extension with out-of-range dtdStart
    {
        auto edid = makeBaseEdid1080p60(256);
        edid[128] = 0x02;
        edid[130] = 0xFF;
        const auto root = makeDrmCase("case6_cta_bad_dtdstart", "card5-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(disp->maxRefreshHz.has_value() && std::abs(*disp->maxRefreshHz - 60.0) < 1e-2);
    }

    // 7. Oversized 8192-byte file: valid magic + all 0xFF
    {
        std::vector<std::uint8_t> edid(8192, 0xFF);
        edid[0] = 0x00;
        edid[7] = 0x00;
        const auto root = makeDrmCase("case7_8192_all_ff", "card6-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(!disp->maxRefreshHz.has_value() ||
                (*disp->maxRefreshHz >= 20.0 && *disp->maxRefreshHz <= 1000.0));
    }

    // 8. Degenerate base timing (pclk != 0, ha == 0, va == 0)
    {
        std::vector<std::uint8_t> edid(128, 0);
        edid[0] = 0x00;
        for (std::size_t i = 1; i <= 6; ++i) {
            edid[i] = 0xFF;
        }
        edid[7] = 0x00;
        edid[54] = 0x10;
        edid[55] = 0x27;
        const auto root = makeDrmCase("case8_zero_res_timing", "card7-DP-1", edid);
        const auto disp = SessionMetadata::detectPrimaryDisplay(root);
        REQUIRE(disp.has_value());
        REQUIRE(!disp->maxRefreshHz.has_value());
    }
}

}  // namespace

int main() {
    testEngineIsRunningTransitions();
    testWriterTimingStatsAndSchema();
    testCliParsing();
    testChildProcessLifecycle();
    testWrapperEndToEnd();
    testSelfResourceOverheadMeasurement();
    testCpuMonitorPerCoreAndAmdK10temp();
    testProcessMonitorTreeSynthetic();
    testWrapperProcessTreeEndToEnd();
    testSysfsGpuMonitorAmdAndIntel();
    testMemorySwapAndDisplayDetection();
    testEdidParserRejectsTruncatedAndCorruptBuffers();
    std::cout << "[Test] All C++ engine, launcher, and writer tests passed." << std::endl;
    return 0;
}
