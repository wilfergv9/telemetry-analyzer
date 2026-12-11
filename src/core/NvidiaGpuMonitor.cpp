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
        loadSymbol(libraryHandle_, "nvmlDeviceGetMemoryInfo", nvmlGetMemoryInfo_);
    if (!symbolsLoaded) {
        unloadLibrary();
        return false;
    }

    // Optional symbols: if missing, only the related metric/metadata falls back or stays N/D
    loadSymbol(libraryHandle_, "nvmlDeviceGetMemoryInfo_v2", nvmlGetMemoryInfoV2_);
    loadSymbol(libraryHandle_, "nvmlDeviceGetPowerUsage", nvmlGetPowerUsage_);
    loadSymbol(libraryHandle_, "nvmlDeviceGetClockInfo", nvmlGetClockInfo_);
    loadSymbol(libraryHandle_, "nvmlDeviceGetCurrentClocksEventReasons", nvmlGetClocksEventReasons_);
    loadSymbol(libraryHandle_, "nvmlDeviceGetCurrentClocksThrottleReasons", nvmlGetClocksThrottleReasons_);
    loadSymbol(libraryHandle_, "nvmlDeviceGetName", nvmlGetDeviceName_);
    loadSymbol(libraryHandle_, "nvmlSystemGetDriverVersion", nvmlGetDriverVersion_);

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

std::optional<GpuInfo> NvidiaGpuMonitor::getDeviceInfo() const {
    if (!isInitialized_) {
        return std::nullopt;
    }

    GpuInfo info;
    info.vendor = "nvidia";

    if (nvmlGetDeviceName_) {
        char nameBuffer[kNvmlTextBufferSize]{};
        if (nvmlGetDeviceName_(device_, nameBuffer, sizeof(nameBuffer)) == kNvmlSuccess &&
            nameBuffer[0] != '\0') {
            info.name = nameBuffer;
        }
    }

    if (nvmlGetDriverVersion_) {
        char versionBuffer[kNvmlTextBufferSize]{};
        if (nvmlGetDriverVersion_(versionBuffer, sizeof(versionBuffer)) == kNvmlSuccess &&
            versionBuffer[0] != '\0') {
            info.driverVersion = versionBuffer;
        }
    }

    unsigned long long usedBytes = 0;
    unsigned long long totalBytes = 0;
    if (queryMemoryBytes(usedBytes, totalBytes)) {
        info.vramTotalMb = static_cast<double>(totalBytes) / kBytesPerMib;
    }

    return info;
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

    unsigned long long usedBytes = 0;
    unsigned long long totalBytes = 0;
    if (queryMemoryBytes(usedBytes, totalBytes)) {
        metrics.vramUsedMb = static_cast<double>(usedBytes) / kBytesPerMib;
        metrics.vramTotalMb = static_cast<double>(totalBytes) / kBytesPerMib;
        if (totalBytes > 0) {
            metrics.vramUsagePercentage =
                static_cast<double>(usedBytes) * 100.0 / static_cast<double>(totalBytes);
        }
    }

    unsigned int powerMilliwatts = 0;
    if (nvmlGetPowerUsage_ && nvmlGetPowerUsage_(device_, &powerMilliwatts) == kNvmlSuccess) {
        metrics.powerWatts = static_cast<double>(powerMilliwatts) / kMilliwattsPerWatt;
    }

    unsigned int clockMhz = 0;
    if (nvmlGetClockInfo_ &&
        nvmlGetClockInfo_(device_, kNvmlClockGraphics, &clockMhz) == kNvmlSuccess) {
        metrics.clockMhz = clockMhz;
    }

    unsigned long long reasons = 0;
    if ((nvmlGetClocksEventReasons_ &&
         nvmlGetClocksEventReasons_(device_, &reasons) == kNvmlSuccess) ||
        (nvmlGetClocksThrottleReasons_ &&
         nvmlGetClocksThrottleReasons_(device_, &reasons) == kNvmlSuccess)) {
        metrics.throttleReasons = static_cast<std::uint64_t>(reasons);
    }

    return metrics;
}

bool NvidiaGpuMonitor::queryMemoryBytes(unsigned long long& usedBytes,
                                        unsigned long long& totalBytes) const {
    // Prefer v2 (matches nvidia-smi); fall back to v1 if v2 is missing or rejected by the driver
    if (nvmlGetMemoryInfoV2_) {
        NvmlMemoryV2 memoryV2{};
        memoryV2.version = static_cast<unsigned int>(sizeof(NvmlMemoryV2)) | (2u << 24);  // NVML_STRUCT_VERSION(Memory, 2)
        if (nvmlGetMemoryInfoV2_(device_, &memoryV2) == kNvmlSuccess) {
            usedBytes = memoryV2.used;
            totalBytes = memoryV2.total;
            return true;
        }
    }

    NvmlMemory memory{};
    if (nvmlGetMemoryInfo_(device_, &memory) == kNvmlSuccess) {
        usedBytes = memory.used;
        totalBytes = memory.total;
        return true;
    }

    return false;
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
    nvmlGetMemoryInfoV2_ = nullptr;
    nvmlGetPowerUsage_ = nullptr;
    nvmlGetClockInfo_ = nullptr;
    nvmlGetClocksEventReasons_ = nullptr;
    nvmlGetClocksThrottleReasons_ = nullptr;
    nvmlGetDeviceName_ = nullptr;
    nvmlGetDriverVersion_ = nullptr;
}
