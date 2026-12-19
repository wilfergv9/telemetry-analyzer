#pragma once

#include <cstdint>
#include <optional>
#include <string>
#include <string_view>

struct ProcessMetrics {
    int pid{0};
    std::string name;
    std::string state;               // single letter: R, S, D, Z, ...
    uint32_t threads{0};
    std::optional<uint64_t> rssKb;   // VmRSS; absent for kernel threads
};

struct SelfResourceSnapshot {
    double userCpuMs{0.0};
    double systemCpuMs{0.0};
    std::optional<double> rssMb;
    std::optional<double> peakRssMb;
};

struct SelfResourceDelta {
    double userCpuMs{0.0};
    double systemCpuMs{0.0};
    double totalCpuMs{0.0};
    double cpuPercentOfWall{0.0};
    std::optional<double> rssMb;
    std::optional<double> peakRssMb;
};

class ProcessMonitor {
public:
    // Reads /proc/<pid>/status; returns nullopt if the process does not exist
    std::optional<ProcessMetrics> getMetrics(int pid);

    // Reads argv[0] from /proc/<pid>/cmdline and returns its filename (splitting on '/' and '\')
    std::optional<std::string> getExecutableName(int pid);

    // Reads the value of one exact key from /proc/<pid>/environ; returns nullopt if unavailable
    std::optional<std::string> getEnvironmentValue(int pid, std::string_view key);

    // Captures current process CPU time (getrusage) and RSS/peak RSS (/proc/self/status + ru_maxrss)
    static SelfResourceSnapshot captureSelfResourceUsage();

    // Computes CPU delta and percent of wall time between two snapshots
    static SelfResourceDelta computeSelfResourceDelta(const SelfResourceSnapshot& start,
                                                      const SelfResourceSnapshot& end,
                                                      double wallDurationMs);
};
