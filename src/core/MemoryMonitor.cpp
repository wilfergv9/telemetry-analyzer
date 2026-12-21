#include "core/MemoryMonitor.hpp"

#include <algorithm>
#include <fstream>
#include <sstream>
#include <string>
#include <utility>

MemoryMonitor::MemoryMonitor(std::filesystem::path meminfoPath)
    : meminfoPath_(std::move(meminfoPath)), meminfoFile_(meminfoPath_) {}

std::optional<MemoryMetrics> MemoryMonitor::getMetrics() {
    if (!meminfoFile_.is_open()) {
        meminfoFile_.open(meminfoPath_);
        if (!meminfoFile_.is_open()) {
            return std::nullopt;
        }
    }

    meminfoFile_.clear();
    meminfoFile_.seekg(0, std::ios::beg);

    uint64_t memTotal = 0;
    uint64_t memAvailable = 0;
    uint64_t swapTotal = 0;
    uint64_t swapFree = 0;

    bool sawMemTotal = false;
    bool sawMemAvailable = false;
    bool sawSwapTotal = false;
    bool sawSwapFree = false;
    std::string line;

    while (std::getline(meminfoFile_, line)) {
        std::istringstream ss(line);
        std::string key;
        uint64_t value = 0;

        if (ss >> key >> value) {
            if (key == "MemTotal:") {
                memTotal = value;
                sawMemTotal = true;
            } else if (key == "MemAvailable:") {
                memAvailable = value;
                sawMemAvailable = true;
            } else if (key == "SwapTotal:") {
                swapTotal = value;
                sawSwapTotal = true;
            } else if (key == "SwapFree:") {
                swapFree = value;
                sawSwapFree = true;
            }
        }

        if (sawMemTotal && sawMemAvailable && sawSwapTotal && sawSwapFree) {
            break;
        }
    }

    if (!sawMemTotal || !sawMemAvailable || memTotal == 0) {
        return std::nullopt;
    }

    MemoryMetrics metrics;
    metrics.totalRamKb = memTotal;
    metrics.availableRamKb = memAvailable;
    metrics.usedRamKb = (memTotal >= memAvailable) ? (memTotal - memAvailable) : 0;
    metrics.ramUsagePercentage = std::clamp(
        (static_cast<double>(metrics.usedRamKb) / static_cast<double>(memTotal)) * 100.0,
        0.0,
        100.0);

    metrics.hasSwapInfo = sawSwapTotal && sawSwapFree;
    if (metrics.hasSwapInfo) {
        metrics.totalSwapKb = swapTotal;
        metrics.freeSwapKb = swapFree;
        metrics.usedSwapKb = (swapTotal >= swapFree) ? (swapTotal - swapFree) : 0;
        if (swapTotal > 0) {
            metrics.swapUsagePercentage = std::clamp(
                (static_cast<double>(metrics.usedSwapKb) / static_cast<double>(swapTotal)) * 100.0,
                0.0,
                100.0);
        }
    }

    return metrics;
}
