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
};
