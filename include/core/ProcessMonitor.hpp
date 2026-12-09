#pragma once

#include <cstdint>
#include <optional>
#include <string>

struct ProcessMetrics {
    int pid{0};
    std::string name;
    std::string state;               // single letter: R, S, D, Z, ...
    uint32_t threads{0};
    std::optional<uint64_t> rssKb;   // VmRSS; absent for kernel threads
};

class ProcessMonitor {
public:
    // Reads /proc/<pid>/status; returns nullopt if the process does not exist
    std::optional<ProcessMetrics> getMetrics(int pid);

    // Reads argv[0] from /proc/<pid>/cmdline and returns its filename (splitting on '/' and '\')
    std::optional<std::string> getExecutableName(int pid);
};
