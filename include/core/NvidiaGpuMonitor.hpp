#pragma once

#include "core/IGpuMonitor.hpp"

#include <optional>

class NvidiaGpuMonitor : public IGpuMonitor {
public:
    NvidiaGpuMonitor() = default;
    ~NvidiaGpuMonitor() override;

    // Owns a dlopen handle and an NVML session: copying would close them twice
    NvidiaGpuMonitor(const NvidiaGpuMonitor&) = delete;
    NvidiaGpuMonitor& operator=(const NvidiaGpuMonitor&) = delete;

    // Loads libnvidia-ml.so.1 at runtime and opens GPU 0; returns false (non-fatal) if unavailable
    bool initialize() override;

    // Reads GPU 0 metrics; returns nullopt if NVML is not initialized
    std::optional<GpuMetrics> getMetrics() override;

private:
    // Minimal NVML C ABI definitions, so nvml.h / CUDA headers are not needed
    using NvmlReturn = int;      // nvmlReturn_t (NVML_SUCCESS == 0)
    using NvmlDevice = void*;    // nvmlDevice_t (opaque pointer)

    struct NvmlUtilization {     // nvmlUtilization_t (percent)
        unsigned int gpu;
        unsigned int memory;
    };

    struct NvmlMemory {          // nvmlMemory_t (bytes)
        unsigned long long total;
        unsigned long long free;
        unsigned long long used;
    };

    using NvmlInitFn = NvmlReturn (*)();
    using NvmlShutdownFn = NvmlReturn (*)();
    using NvmlGetHandleByIndexFn = NvmlReturn (*)(unsigned int, NvmlDevice*);
    using NvmlGetUtilizationFn = NvmlReturn (*)(NvmlDevice, NvmlUtilization*);
    using NvmlGetTemperatureFn = NvmlReturn (*)(NvmlDevice, int, unsigned int*);
    using NvmlGetMemoryInfoFn = NvmlReturn (*)(NvmlDevice, NvmlMemory*);
    using NvmlGetPowerUsageFn = NvmlReturn (*)(NvmlDevice, unsigned int*);

    static constexpr NvmlReturn kNvmlSuccess = 0;
    static constexpr int kNvmlTemperatureGpu = 0;  // NVML_TEMPERATURE_GPU

    void unloadLibrary();

    void* libraryHandle_{nullptr};
    NvmlDevice device_{nullptr};
    bool isInitialized_{false};

    NvmlInitFn nvmlInit_{nullptr};
    NvmlShutdownFn nvmlShutdown_{nullptr};
    NvmlGetHandleByIndexFn nvmlGetHandleByIndex_{nullptr};
    NvmlGetUtilizationFn nvmlGetUtilization_{nullptr};
    NvmlGetTemperatureFn nvmlGetTemperature_{nullptr};
    NvmlGetMemoryInfoFn nvmlGetMemoryInfo_{nullptr};
    NvmlGetPowerUsageFn nvmlGetPowerUsage_{nullptr};
};
