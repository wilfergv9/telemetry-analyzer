#pragma once

#include <cstdint>
#include <filesystem>
#include <optional>
#include <string>
#include <string_view>
#include <vector>

struct ProcessMetrics {
    int pid{0};
    std::string name;
    std::string state;               // single letter: R, S, D, Z, ...
    uint32_t threads{0};
    std::optional<uint64_t> rssKb;   // VmRSS; absent for kernel threads
};

struct ProcessTreeMetrics {
    uint32_t processCount{0};
    uint32_t totalThreads{0};
    std::optional<uint64_t> totalRssKb;
    int primaryPid{0};
    std::string primaryName;
    std::optional<uint64_t> primaryRssKb;
    std::vector<int> livePids;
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
    explicit ProcessMonitor(std::filesystem::path procRoot = "/proc");

    // Reads <procRoot>/<pid>/status; returns nullopt if the process does not exist
    std::optional<ProcessMetrics> getMetrics(int pid);

    // Reads argv[0] from <procRoot>/<pid>/cmdline and returns its filename (splitting on '/' and '\')
    std::optional<std::string> getExecutableName(int pid);

    // Reads the value of one exact key from <procRoot>/<pid>/environ; returns nullopt if unavailable
    std::optional<std::string> getEnvironmentValue(int pid, std::string_view key);

    // Returns true for known thin shells, Steam/Proton launchers, and Wine service processes
    static bool isWrapperProcessName(std::string_view name);

    // Extracts only the directory name of the first entry in a ':'-separated list containing "proton"
    static std::optional<std::string> extractProtonCompatTool(std::string_view toolPaths);

    // Fast tree scan via <procRoot>/<pid>/stat returning non-zombie/non-dead PIDs in the tree
    std::vector<int> listLiveTreePids(int rootPid, int subreaperPid = 0) const;

    // Aggregates threads/RSS across the live process tree and selects the primary process
    std::optional<ProcessTreeMetrics> getTreeMetrics(int rootPid, int subreaperPid = 0);

    // Captures current process CPU time (getrusage) and RSS/peak RSS (/proc/self/status + ru_maxrss)
    static SelfResourceSnapshot captureSelfResourceUsage();

    // Computes CPU delta and percent of wall time between two snapshots
    static SelfResourceDelta computeSelfResourceDelta(const SelfResourceSnapshot& start,
                                                      const SelfResourceSnapshot& end,
                                                      double wallDurationMs);

private:
    std::filesystem::path procRoot_{"/proc"};
};
