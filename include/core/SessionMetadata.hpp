#pragma once

#include "core/IGpuMonitor.hpp"
#include "core/ProcessMonitor.hpp"

#include <cstddef>
#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>

struct WriteTimingStats {
    std::size_t writeCount{0};
    double totalDurationUs{0.0};
    double avgDurationUs{0.0};
    double maxDurationUs{0.0};
};

struct DisplayInfo {
    std::string connector;
    std::optional<std::string> resolution;
    std::optional<double> maxRefreshHz;
};

struct SystemInfo {
    std::optional<std::string> cpuModel;
    std::optional<uint64_t> ramTotalMb;
    std::optional<uint64_t> swapTotalMb;
    std::optional<std::string> kernel;
    std::optional<std::string> distro;
    std::optional<DisplayInfo> display;
};

struct TargetProcessInfo {
    int pid{0};
    std::string name;
    bool exited{false};
    std::optional<std::string> steamAppId;
    std::optional<std::string> compatTool;
    std::optional<std::string> launchMode;
    std::optional<int> exitCode;
    std::optional<int> exitSignal;
    bool processTree{false};
    std::optional<uint32_t> peakProcessCount;
    std::optional<std::string> primaryProcessName;
    std::optional<int> primaryPid;
};

struct SessionMetadata {
    static constexpr int kSchemaVersion = 1;

    int schemaVersion{kSchemaVersion};
    std::string engineVersion;
    std::string sessionId;
    int64_t startedAtMs{0};
    std::optional<int64_t> endedAtMs;
    std::optional<int64_t> durationMs;
    std::optional<std::string> stopReason;  // null while running; "sigint" or "process_exit" when finished
    int64_t sampleIntervalMs{0};
    std::size_t samplesCollected{0};

    SystemInfo system;
    std::optional<GpuInfo> gpu;
    std::optional<TargetProcessInfo> targetProcess;
    std::optional<WriteTimingStats> writeTiming;
    std::optional<SelfResourceDelta> engineSelfOverhead;

    // Discovers the primary connected DRM display connector, native resolution, and EDID max refresh rate
    static std::optional<DisplayInfo> detectPrimaryDisplay(
        const std::filesystem::path& drmRoot = "/sys/class/drm");

    // Reads CPU model (/proc/cpuinfo), total RAM/Swap (MemoryMonitor), kernel (uname), distro (/etc/os-release), and display (DRM/EDID)
    static SystemInfo collectSystemInfo(
        const std::filesystem::path& drmRoot = "/sys/class/drm",
        const std::filesystem::path& meminfoPath = "/proc/meminfo");

    // Serializes metadata as formatted JSON and writes it atomically via a temporary file
    bool writeJson(const std::filesystem::path& filePath) const;
};
