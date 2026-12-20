#pragma once

#include <cstdint>
#include <filesystem>
#include <fstream>
#include <optional>
#include <string>
#include <vector>

struct CpuUsageMetrics {
    std::optional<double> totalUsagePercent;
    std::optional<double> maxCoreUsagePercent;
    std::vector<double> perCoreUsagePercent;
};

class CPUMonitor {
public:
    explicit CPUMonitor(std::filesystem::path procStatPath = "/proc/stat",
                        std::filesystem::path hwmonBasePath = "/sys/class/hwmon");

    // Locates a supported CPU hwmon sensor (Intel coretemp, AMD k10temp/zenpower) and opens /proc/stat
    bool initialize();

    // Clears previous aggregate and per-core snapshots so the next session starts fresh
    void reset();

    // Reads CPU package/die temperature in degrees Celsius
    std::optional<double> getPackageTemperature();

    // Returns the discovered hwmon driver name ("coretemp", "k10temp", "zenpower"), if any
    std::optional<std::string> tempSensorDriver() const;

    // Reads /proc/stat once and computes aggregate + per-core + max-core CPU usage percentages
    CpuUsageMetrics getUsageMetrics();

    // Backwards-compatible helper returning aggregate CPU utilization percentage
    std::optional<double> getCpuUsagePercentage();

private:
    struct CpuTimeSnapshot {
        uint64_t activeTime{0};
        uint64_t totalTime{0};
    };

    struct ProcStatSnapshot {
        CpuTimeSnapshot aggregate;
        std::vector<std::optional<CpuTimeSnapshot>> perCore;
    };

    std::filesystem::path procStatPath_;
    std::filesystem::path hwmonBasePath_;
    std::ifstream statFile_;
    std::ifstream tempFile_;
    bool hasTempSensor_{false};
    std::optional<std::string> tempSensorDriver_;
    std::optional<ProcStatSnapshot> previousSnapshot_;

    std::optional<std::pair<std::filesystem::path, std::string>> findCpuTempPath() const;
    std::optional<ProcStatSnapshot> readProcStatSnapshot();
};
