#include "core/NvidiaGpuMonitor.hpp"

#include <dlfcn.h>

namespace {

// Resolves a symbol from the loaded library into a typed function pointer
template <typename Fn>
bool loadSymbol(void* library, const char* name, Fn& function) {
    function = reinterpret_cast<Fn>(dlsym(library, name));
    return function != nullptr;
}

constexpr double kBytesPerMib = 1024.0 * 1024.0;
constexpr double kMilliwattsPerWatt = 1000.0;

}  // namespace

NvidiaGpuMonitor::~NvidiaGpuMonitor() {
    if (isInitialized_) {
        nvmlShutdown_();
    }
    unloadLibrary();
}

bool NvidiaGpuMonitor::initialize() {
    if (isInitialized_) {
        return true;
    }

    // NVML ships with the NVIDIA driver; it is absent on machines without one
    libraryHandle_ = dlopen("libnvidia-ml.so.1", RTLD_LAZY | RTLD_LOCAL);
    if (!libraryHandle_) {
        return false;
    }

    const bool symbolsLoaded =
        loadSymbol(libraryHandle_, "nvmlInit_v2", nvmlInit_) &&
        loadSymbol(libraryHandle_, "nvmlShutdown", nvmlShutdown_) &&
        loadSymbol(libraryHandle_, "nvmlDeviceGetHandleByIndex_v2", nvmlGetHandleByIndex_) &&
        loadSymbol(libraryHandle_, "nvmlDeviceGetUtilizationRates", nvmlGetUtilization_) &&
        loadSymbol(libraryHandle_, "nvmlDeviceGetTemperature", nvmlGetTemperature_) &&
        loadSymbol(libraryHandle_, "nvmlDeviceGetMemoryInfo", nvmlGetMemoryInfo_) &&
        loadSymbol(libraryHandle_, "nvmlDeviceGetPowerUsage", nvmlGetPowerUsage_);
    if (!symbolsLoaded) {
        unloadLibrary();
        return false;
    }

    if (nvmlInit_() != kNvmlSuccess) {
        unloadLibrary();
        return false;
    }

    // Only the first GPU is monitored for now
    if (nvmlGetHandleByIndex_(0, &device_) != kNvmlSuccess) {
        nvmlShutdown_();
        unloadLibrary();
        return false;
    }

    isInitialized_ = true;
    return true;
}

std::optional<GpuMetrics> NvidiaGpuMonitor::getMetrics() {
    if (!isInitialized_) {
        return std::nullopt;
    }

    GpuMetrics metrics;

    NvmlUtilization utilization{};
    if (nvmlGetUtilization_(device_, &utilization) == kNvmlSuccess) {
        metrics.usagePercentage = static_cast<double>(utilization.gpu);
    }

    unsigned int temperature = 0;
    if (nvmlGetTemperature_(device_, kNvmlTemperatureGpu, &temperature) == kNvmlSuccess) {
        metrics.temperatureCelsius = static_cast<double>(temperature);
    }

    NvmlMemory memory{};
    if (nvmlGetMemoryInfo_(device_, &memory) == kNvmlSuccess) {
        metrics.vramUsedMb = static_cast<double>(memory.used) / kBytesPerMib;
        metrics.vramTotalMb = static_cast<double>(memory.total) / kBytesPerMib;
        if (memory.total > 0) {
            metrics.vramUsagePercentage =
                static_cast<double>(memory.used) * 100.0 / static_cast<double>(memory.total);
        }
    }

    unsigned int powerMilliwatts = 0;
    if (nvmlGetPowerUsage_(device_, &powerMilliwatts) == kNvmlSuccess) {
        metrics.powerWatts = static_cast<double>(powerMilliwatts) / kMilliwattsPerWatt;
    }

    return metrics;
}

void NvidiaGpuMonitor::unloadLibrary() {
    if (libraryHandle_) {
        dlclose(libraryHandle_);
    }
    libraryHandle_ = nullptr;
    device_ = nullptr;
    isInitialized_ = false;

    nvmlInit_ = nullptr;
    nvmlShutdown_ = nullptr;
    nvmlGetHandleByIndex_ = nullptr;
    nvmlGetUtilization_ = nullptr;
    nvmlGetTemperature_ = nullptr;
    nvmlGetMemoryInfo_ = nullptr;
    nvmlGetPowerUsage_ = nullptr;
}
