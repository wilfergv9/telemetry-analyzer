#pragma once

#include <chrono>
#include <cstdint>
#include <optional>

struct TelemetrySample {
    std::chrono::system_clock::time_point timestamp;
    std::optional<double> cpuUsagePercentage;
    std::optional<double> cpuTemperatureCelsius;
    std::optional<double> ramUsageMb;
    std::optional<double> ramUsagePercentage;
    std::optional<uint32_t> processThreads;
    std::optional<double> processRssMb;
    std::optional<double> gpuUsagePercentage;
    std::optional<double> gpuTemperatureCelsius;
    std::optional<double> vramUsedMb;
    std::optional<double> vramUsagePercentage;
    std::optional<double> gpuPowerWatts;
    std::optional<unsigned int> gpuClockMhz;
    std::optional<std::uint64_t> gpuThrottleReasons;
    std::optional<double> cpuMaxCoreUsagePercentage;
    std::optional<double> swapUsageMb;
    std::optional<double> swapUsagePercentage;
};
