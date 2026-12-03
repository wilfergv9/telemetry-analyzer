#pragma once

#include "core/CPUMonitor.hpp"
#include "core/MemoryMonitor.hpp"
#include "core/ProcessMonitor.hpp"
#include "core/TelemetrySample.hpp"

#include <chrono>
#include <functional>
#include <mutex>
#include <optional>
#include <thread>
#include <vector>

using SampleCallback = std::function<void(const TelemetrySample&)>;
class TelemetryEngine {
public:
    explicit TelemetryEngine(std::chrono::milliseconds sampleInterval = std::chrono::milliseconds(500));
    ~TelemetryEngine();

    // Prevent copies to avoid accidental thread/resource duplication
    TelemetryEngine(const TelemetryEngine&) = delete;
    TelemetryEngine& operator=(const TelemetryEngine&) = delete;

    bool initialize();
    void start();
    void stop();

    bool isRunning() const;
    std::vector<TelemetrySample> getSamples() const;

    // Must be called before start(): the worker thread reads the callback without a lock
    void setSampleCallback(SampleCallback callback);

    // Must be called before start(): the worker thread reads the PID without a lock
    void setTargetPid(int pid);

private:
    void samplingLoop(std::stop_token stopToken);

    std::chrono::milliseconds sampleInterval_;
    CPUMonitor cpuMonitor_;
    MemoryMonitor memoryMonitor_;
    ProcessMonitor processMonitor_;
    std::optional<int> targetPid_;

    mutable std::mutex samplesMutex_;
    std::vector<TelemetrySample> samples_;
    SampleCallback sampleCallback_;

    std::jthread workerThread_;
    bool isInitialized_{false};
};