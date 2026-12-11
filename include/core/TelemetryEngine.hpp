#pragma once

#include "core/CPUMonitor.hpp"
#include "core/IGpuMonitor.hpp"
#include "core/MemoryMonitor.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/TelemetrySample.hpp"

#include <atomic>
#include <chrono>
#include <cstddef>
#include <functional>
#include <memory>
#include <mutex>
#include <optional>
#include <thread>
#include <vector>

using SampleCallback = std::function<void(const TelemetrySample&)>;
using ProcessExitCallback = std::function<void(int, std::chrono::system_clock::time_point)>;
class TelemetryEngine {
public:
    static constexpr std::size_t kDefaultMaxSamples = 1000;

    explicit TelemetryEngine(std::chrono::milliseconds sampleInterval = std::chrono::milliseconds(500),
                             std::size_t maxSamples = kDefaultMaxSamples);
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

    mutable std::mutex samplesMutex_;
    std::vector<TelemetrySample> samples_;
    std::size_t nextSampleIndex_{0};
    SampleCallback sampleCallback_;
    ProcessExitCallback processExitCallback_;
    bool processExitNotified_{false};

    std::jthread workerThread_;
    std::atomic<bool> running_{false};
    bool isInitialized_{false};
};