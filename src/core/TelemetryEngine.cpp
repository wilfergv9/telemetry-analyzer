#include "core/TelemetryEngine.hpp"
#include "core/SysfsGpuMonitor.hpp"
#include <algorithm>
#include <iostream>
#include <utility>

namespace {

// Ensures running_ returns to false on every worker exit path (normal stop, early return, exception)
class AtomicRunningGuard {
public:
    explicit AtomicRunningGuard(std::atomic<bool>& flag) noexcept : flag_(flag) {}
    ~AtomicRunningGuard() {
        flag_.store(false, std::memory_order_release);
    }

    AtomicRunningGuard(const AtomicRunningGuard&) = delete;
    AtomicRunningGuard& operator=(const AtomicRunningGuard&) = delete;

private:
    std::atomic<bool>& flag_;
};

}  // namespace

TelemetryEngine::TelemetryEngine(std::chrono::milliseconds sampleInterval, std::size_t maxSamples)
    : TelemetryEngine(sampleInterval, maxSamples, createDefaultGpuMonitor()) {}

TelemetryEngine::TelemetryEngine(std::chrono::milliseconds sampleInterval,
                                 std::size_t maxSamples,
                                 std::unique_ptr<IGpuMonitor> gpuMonitor)
    : sampleInterval_(sampleInterval), maxSamples_(maxSamples),
      gpuMonitor_(std::move(gpuMonitor)) {
    samples_.reserve(maxSamples_);
}

TelemetryEngine::~TelemetryEngine() {
    stop();
}

bool TelemetryEngine::initialize() {
    if (isRunning()) {
        return false;
    }

    if (!cpuMonitor_.initialize()) {
        std::cerr << "[TelemetryEngine] Failed to initialize CPUMonitor." << std::endl;
        isInitialized_ = false;
        return false;
    }

    // GPU metrics are optional: without a supported GPU the engine keeps running with N/D
    if (gpuMonitor_ && !gpuMonitor_->initialize()) {
        std::cerr << "[TelemetryEngine] No supported GPU available (NVML / DRM sysfs); GPU metrics will be N/D." << std::endl;
        gpuMonitor_.reset();
    }

    isInitialized_ = true;
    return true;
}

void TelemetryEngine::start() {
    if (!isInitialized_ || running_.load(std::memory_order_acquire)) {
        return;
    }

    // Reap a finished worker thread from an earlier run before launching a new one
    if (workerThread_.joinable()) {
        workerThread_.request_stop();
        workerThread_.join();
    }

    {
        std::lock_guard<std::mutex> lock(samplesMutex_);
        samples_.clear();
        samples_.reserve(maxSamples_);
        nextSampleIndex_ = 0;
        treeSummary_ = ProcessTreeSummary{};
        inspectedEnvPids_.clear();
    }

    cpuMonitor_.reset();
    if (gpuMonitor_) {
        gpuMonitor_->reset();
    }
    processExitNotified_ = false;
    running_.store(true, std::memory_order_release);

    // Launch worker thread with automatic cancellation token
    try {
        workerThread_ = std::jthread([this](std::stop_token stopToken) {
            samplingLoop(stopToken);
        });
    } catch (...) {
        running_.store(false, std::memory_order_release);
        throw;
    }
}

void TelemetryEngine::stop() {
    if (workerThread_.joinable()) {
        workerThread_.request_stop();
        workerThread_.join();
    }
    running_.store(false, std::memory_order_release);
}

bool TelemetryEngine::isRunning() const {
    return running_.load(std::memory_order_acquire);
}

std::vector<TelemetrySample> TelemetryEngine::getSamples() const {
    std::lock_guard<std::mutex> lock(samplesMutex_);
    if (samples_.size() < maxSamples_ || nextSampleIndex_ == 0) {
        return samples_;
    }

    std::vector<TelemetrySample> ordered;
    ordered.reserve(samples_.size());
    const auto splitOffset = static_cast<std::ptrdiff_t>(nextSampleIndex_);
    ordered.insert(ordered.end(), samples_.begin() + splitOffset, samples_.end());
    ordered.insert(ordered.end(), samples_.begin(), samples_.begin() + splitOffset);
    return ordered;
}

std::optional<GpuInfo> TelemetryEngine::getGpuInfo() const {
    if (!isInitialized_ || !gpuMonitor_) {
        return std::nullopt;
    }
    return gpuMonitor_->getDeviceInfo();
}

void TelemetryEngine::setSampleCallback(SampleCallback callback) {
    if (isRunning()) {
        return;
    }
    sampleCallback_ = callback;
}

void TelemetryEngine::setTargetPid(int pid) {
    if (isRunning()) {
        return;
    }
    targetPid_ = pid;
}

void TelemetryEngine::setProcessTreeTracking(bool enabled, int subreaperPid) {
    if (isRunning()) {
        return;
    }
    trackProcessTree_ = enabled;
    subreaperPid_ = enabled ? subreaperPid : 0;
}

ProcessTreeSummary TelemetryEngine::getProcessTreeSummary() const {
    std::lock_guard<std::mutex> lock(samplesMutex_);
    return treeSummary_;
}

void TelemetryEngine::setProcessExitCallback(ProcessExitCallback callback) {
    if (isRunning()) {
        return;
    }
    processExitCallback_ = callback;
}

void TelemetryEngine::samplingLoop(std::stop_token stopToken) {
    const AtomicRunningGuard runningGuard(running_);
    auto nextTick = std::chrono::steady_clock::now();
    while (!stopToken.stop_requested()) {
        auto cpuMetrics = cpuMonitor_.getUsageMetrics();
        auto cpuTemp = cpuMonitor_.getPackageTemperature();
        auto memMetrics = memoryMonitor_.getMetrics();
        auto gpuMetrics = gpuMonitor_ ? gpuMonitor_->getMetrics() : std::nullopt;

        TelemetrySample sample;
        sample.timestamp = std::chrono::system_clock::now();
        sample.cpuUsagePercentage = cpuMetrics.totalUsagePercent;
        sample.cpuMaxCoreUsagePercentage = cpuMetrics.maxCoreUsagePercent;
        sample.cpuTemperatureCelsius = cpuTemp;  // std::optional<double> can hold nullopt if temperature is unavailable

        if (memMetrics) {
            sample.ramUsageMb = static_cast<double>(memMetrics->usedRamKb) / 1024.0;
            sample.ramUsagePercentage = memMetrics->ramUsagePercentage;
            if (memMetrics->hasSwapInfo) {
                sample.swapUsageMb = static_cast<double>(memMetrics->usedSwapKb) / 1024.0;
                sample.swapUsagePercentage = memMetrics->swapUsagePercentage;
            }
        }

        if (gpuMetrics) {
            sample.gpuUsagePercentage = gpuMetrics->usagePercentage;
            sample.gpuTemperatureCelsius = gpuMetrics->temperatureCelsius;
            sample.vramUsedMb = gpuMetrics->vramUsedMb;
            sample.vramUsagePercentage = gpuMetrics->vramUsagePercentage;
            sample.gpuPowerWatts = gpuMetrics->powerWatts;
            sample.gpuClockMhz = gpuMetrics->clockMhz;
            sample.gpuThrottleReasons = gpuMetrics->throttleReasons;
        }

        bool targetProcessExited = false;
        if (targetPid_) {
            if (trackProcessTree_) {
                auto treeMetrics = processMonitor_.getTreeMetrics(*targetPid_, subreaperPid_);
                if (!treeMetrics) {
                    targetProcessExited = true;
                } else {
                    sample.processThreads = treeMetrics->totalThreads;
                    if (treeMetrics->totalRssKb) {
                        sample.processRssMb = static_cast<double>(*treeMetrics->totalRssKb) / 1024.0;
                    }

                    const bool candidateNonWrapper =
                        !ProcessMonitor::isWrapperProcessName(treeMetrics->primaryName);
                    const uint64_t candidateRssKb = treeMetrics->primaryRssKb.value_or(0);
                    bool shouldInspectEnv = false;
                    {
                        std::lock_guard<std::mutex> lock(samplesMutex_);
                        if (treeMetrics->processCount > treeSummary_.peakProcessCount) {
                            treeSummary_.peakProcessCount = treeMetrics->processCount;
                        }
                        const bool replacePrimary =
                            !treeSummary_.primaryPid.has_value() ||
                            (candidateNonWrapper && !treeSummary_.primaryIsNonWrapper) ||
                            (candidateNonWrapper == treeSummary_.primaryIsNonWrapper &&
                             candidateRssKb > treeSummary_.primaryPeakRssKb);
                        if (replacePrimary) {
                            treeSummary_.primaryPid = treeMetrics->primaryPid;
                            treeSummary_.primaryProcessName = treeMetrics->primaryName;
                            treeSummary_.primaryIsNonWrapper = candidateNonWrapper;
                            treeSummary_.primaryPeakRssKb = candidateRssKb;
                        }
                        if (treeMetrics->primaryPid > 0 &&
                            inspectedEnvPids_.insert(treeMetrics->primaryPid).second) {
                            shouldInspectEnv = true;
                        }
                    }

                    if (shouldInspectEnv) {
                        std::optional<std::string> steamAppId =
                            processMonitor_.getEnvironmentValue(treeMetrics->primaryPid, "SteamAppId");
                        if (!steamAppId || steamAppId->empty()) {
                            steamAppId = processMonitor_.getEnvironmentValue(
                                treeMetrics->primaryPid, "STEAM_COMPAT_APP_ID");
                        }
                        if (steamAppId && steamAppId->empty()) {
                            steamAppId.reset();
                        }

                        std::optional<std::string> compatTool;
                        if (const auto toolPaths = processMonitor_.getEnvironmentValue(
                                treeMetrics->primaryPid, "STEAM_COMPAT_TOOL_PATHS")) {
                            compatTool = ProcessMonitor::extractProtonCompatTool(*toolPaths);
                        }

                        if (steamAppId || compatTool) {
                            std::lock_guard<std::mutex> lock(samplesMutex_);
                            if (!treeSummary_.discoveredSteamAppId && steamAppId) {
                                treeSummary_.discoveredSteamAppId = std::move(steamAppId);
                            }
                            if (!treeSummary_.discoveredCompatTool && compatTool) {
                                treeSummary_.discoveredCompatTool = std::move(compatTool);
                            }
                        }
                    }
                }
            } else {
                auto processMetrics = processMonitor_.getMetrics(*targetPid_);
                if (!processMetrics || processMetrics->state == "Z" || processMetrics->state == "X") {
                    targetProcessExited = true;
                } else {
                    sample.processThreads = processMetrics->threads;
                    if (processMetrics->rssKb) {
                        sample.processRssMb = static_cast<double>(*processMetrics->rssKb) / 1024.0;
                    }
                }
            }
        }

        {
            std::lock_guard<std::mutex> lock(samplesMutex_);
            if (maxSamples_ > 0) {
                if (samples_.size() < maxSamples_) {
                    samples_.push_back(sample);
                } else {
                    samples_[nextSampleIndex_] = sample;
                    nextSampleIndex_ = (nextSampleIndex_ + 1) % maxSamples_;
                }
            }
        }

        if (sampleCallback_) {
            sampleCallback_(sample);
        }

        if (targetProcessExited && !processExitNotified_) {
            processExitNotified_ = true;
            if (processExitCallback_) {
                processExitCallback_(*targetPid_, sample.timestamp);
            }
        }

        // Advance deadline from the previous tick to avoid cumulative drift
        nextTick += sampleInterval_;
        const auto afterWork = std::chrono::steady_clock::now();
        if (nextTick <= afterWork) {
            nextTick = afterWork;
        }

        // Sleep in short slices so stop requests are noticed promptly
        while (!stopToken.stop_requested()) {
            const auto now = std::chrono::steady_clock::now();
            if (now >= nextTick) {
                break;
            }
            std::this_thread::sleep_until(std::min(nextTick, now + std::chrono::milliseconds(50)));
        }
    }
}