#pragma once

#include <cstdint>
#include <filesystem>
#include <fstream>
#include <optional>

struct MemoryMetrics {
    uint64_t totalRamKb{0};
    uint64_t availableRamKb{0};
    uint64_t usedRamKb{0};
    double ramUsagePercentage{0.0};

    bool hasSwapInfo{false};
    uint64_t totalSwapKb{0};
    uint64_t freeSwapKb{0};
    uint64_t usedSwapKb{0};
    std::optional<double> swapUsagePercentage;  // nullopt when swap is disabled (totalSwapKb == 0) or missing
};

class MemoryMonitor {
public:
    explicit MemoryMonitor(std::filesystem::path meminfoPath = "/proc/meminfo");

    // Reads /proc/meminfo (or injected path) and returns system RAM/Swap metrics
    std::optional<MemoryMetrics> getMetrics();

private:
    std::filesystem::path meminfoPath_;
    std::ifstream meminfoFile_;
};
