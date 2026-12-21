#pragma once

#include "core/CPUMonitor.hpp"
#include "core/IGpuMonitor.hpp"
#include "core/MemoryMonitor.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/TelemetrySample.hpp"

#include <atomic>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <string>
#include <thread>
#include <unordered_set>
#include <vector>

struct ProcessTreeSummary {
    uint32_t peakProcessCount{0};
    std::optional<int> primaryPid;
    std::optional<std::string> primaryProcessName;
    bool primaryIsNonWrapper{false};
    uint64_t primaryPeakRssKb{0};
    std::optional<std::string> discoveredSteamAppId;
    std::optional<std::string> discoveredCompatTool;
};

using SampleCallback = std::function<void(const TelemetrySample&)>;
using ProcessExitCallback = std::function<void(int, std::chrono::system_clock::time_point)>;
class TelemetryEngine {
public:
    static constexpr std::size_t kDefaultMaxSamples = 1000;

    explicit TelemetryEngine(std::chrono::milliseconds sampleInterval = std::chrono::milliseconds(500),
                             std::size_t maxSamples = kDefaultMaxSamples);
    TelemetryEngine(std::chrono::milliseconds sampleInterval,
                    std::size_t maxSamples,
                    std::unique_ptr<IGpuMonitor> gpuMonitor);
    ~TelemetryEngine();

    // Prevent copies to avoid accidental thread/resource duplication
    TelemetryEngine(const TelemetryEngine&) = delete;
    TelemetryEngine& operator=(const TelemetryEngine&) = delete;

    bool initialize();
    void start();
    void stop();

    bool isRunning() const;
    std::vector<TelemetrySample> getSamples() const;
    std::optional<GpuInfo> getGpuInfo() const;

    // Must be called before start(): ignored if the engine is already running
    void setSampleCallback(SampleCallback callback);

    // Must be called before start(): ignored if the engine is already running
    void setTargetPid(int pid);

    // Must be called before start(): enables tree-wide threads/RSS aggregation and primary process selection
    void setProcessTreeTracking(bool enabled, int subreaperPid = 0);

    // Returns summary statistics collected when process-tree tracking is enabled
    ProcessTreeSummary getProcessTreeSummary() const;

    // Must be called before start(): ignored if the engine is already running
    void setProcessExitCallback(ProcessExitCallback callback);

private:
    void samplingLoop(std::stop_token stopToken);

    std::chrono::milliseconds sampleInterval_;
    std::size_t maxSamples_;
    CPUMonitor cpuMonitor_;
    MemoryMonitor memoryMonitor_;
    ProcessMonitor processMonitor_;
    std::unique_ptr<IGpuMonitor> gpuMonitor_;  // null when no supported GPU is available
    std::optional<int> targetPid_;
    bool trackProcessTree_{false};
    int subreaperPid_{0};

    mutable std::mutex samplesMutex_;
    std::vector<TelemetrySample> samples_;
    std::size_t nextSampleIndex_{0};
    ProcessTreeSummary treeSummary_;
    std::unordered_set<int> inspectedEnvPids_;
    SampleCallback sampleCallback_;
    ProcessExitCallback processExitCallback_;
    bool processExitNotified_{false};

    std::jthread workerThread_;
    std::atomic<bool> running_{false};
    bool isInitialized_{false};
};