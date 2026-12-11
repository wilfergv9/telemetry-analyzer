#include "core/CsvSessionWriter.hpp"
#include "core/TelemetryEngine.hpp"

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <string>
#include <thread>
#include <unistd.h>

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
            "vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons");

    // Verify metadata.json schema keys stay unchanged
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
    REQUIRE(metaText.find("write_timing") == std::string::npos);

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

}  // namespace

int main() {
    testEngineIsRunningTransitions();
    testWriterTimingStatsAndSchema();
    std::cout << "[Test] All C++ engine and writer tests passed." << std::endl;
    return 0;
}
