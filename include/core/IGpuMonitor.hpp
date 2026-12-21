#pragma once

#include <cstdint>
#include <optional>
#include <string>

struct GpuInfo {
    std::string vendor;
    std::optional<std::string> name;
    std::optional<std::string> driverVersion;
    std::optional<double> vramTotalMb;
};

struct GpuMetrics {
    std::optional<double> usagePercentage;
    std::optional<double> temperatureCelsius;
    std::optional<double> vramUsedMb;
    std::optional<double> vramTotalMb;
    std::optional<double> vramUsagePercentage;
    std::optional<double> powerWatts;
    std::optional<unsigned int> clockMhz;
    std::optional<std::uint64_t> throttleReasons;
};

// Common interface for vendor-specific GPU backends (NVIDIA via NVML; AMD/Intel via DRM sysfs)
class IGpuMonitor {
public:
    virtual ~IGpuMonitor() = default;

    // Returns false (non-fatal) if the backend or the GPU is not available
    virtual bool initialize() = 0;

    // Resets any stateful delta counters (e.g. RC6 idle residency or energy counters) before a new run
    virtual void reset() {}

    // Returns static device metadata (vendor, model, driver, total VRAM) if initialized
    virtual std::optional<GpuInfo> getDeviceInfo() const = 0;

    // Returns nullopt if not initialized; unsupported metrics are left as nullopt individually
    virtual std::optional<GpuMetrics> getMetrics() = 0;
};
