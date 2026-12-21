#pragma once

#include "core/IGpuMonitor.hpp"

#include <chrono>
#include <cstdint>
#include <filesystem>
#include <functional>
#include <memory>
#include <optional>
#include <string>

enum class SysfsGpuVendorFilter {
    Any,
    AmdOnly,
    IntelOnly,
};

// Linux DRM / sysfs GPU backend supporting AMD (amdgpu, 0x1002) and Intel (i915 / xe, 0x8086)
class SysfsGpuMonitor : public IGpuMonitor {
public:
    using SteadyClockFn = std::function<std::chrono::steady_clock::time_point()>;

    explicit SysfsGpuMonitor(
        std::filesystem::path drmRoot = "/sys/class/drm",
        SysfsGpuVendorFilter vendorFilter = SysfsGpuVendorFilter::Any,
        std::string preferredCard = "",
        std::filesystem::path moduleRoot = "/sys/module",
        SteadyClockFn clockFn = std::chrono::steady_clock::now);

    bool initialize() override;
    void reset() override;
    std::optional<GpuInfo> getDeviceInfo() const override;
    std::optional<GpuMetrics> getMetrics() override;

    const std::string& selectedCardName() const noexcept { return cardName_; }

private:
    std::optional<double> readUsagePercent();
    std::optional<double> readTemperatureCelsius() const;
    std::optional<double> readPowerWatts();
    std::optional<unsigned int> readClockMhz() const;

    std::filesystem::path drmRoot_;
    SysfsGpuVendorFilter vendorFilter_;
    std::string preferredCard_;
    std::filesystem::path moduleRoot_;
    SteadyClockFn clockFn_;

    bool isInitialized_{false};
    std::string cardName_;
    std::filesystem::path cardPath_;
    std::filesystem::path devicePath_;
    std::optional<std::filesystem::path> hwmonPath_;
    GpuInfo deviceInfo_;

    std::optional<std::uint64_t> prevIdleResidencyMs_;
    std::chrono::steady_clock::time_point prevIdleSampleTime_{};

    std::optional<std::uint64_t> prevEnergyMicrojoules_;
    std::chrono::steady_clock::time_point prevEnergySampleTime_{};
};

// Builds the default GPU backend (NVML first, falling back to Linux DRM/sysfs; overridable via
// TELEMETRY_GPU_VENDOR=auto|nvidia|amd|intel|sysfs and TELEMETRY_DRM_CARD=cardN).
std::unique_ptr<IGpuMonitor> createDefaultGpuMonitor();
