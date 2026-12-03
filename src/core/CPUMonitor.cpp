#include "core/CPUMonitor.hpp"
#include <fstream>
#include <sstream>

namespace fs = std::filesystem;

CPUMonitor::CPUMonitor() = default;

bool CPUMonitor::initialize() {
    statFile_.close();
    statFile_.clear();
    statFile_.open("/proc/stat");

    tempFile_.close();
    tempFile_.clear();
    hasTempSensor_ = false;

    auto pathOpt = findCoretempPath();
    if (pathOpt) {
        tempFile_.open(*pathOpt);
        hasTempSensor_ = tempFile_.is_open();  // temperature sensor found and opened
    }

    reset();
    return statFile_.is_open();
}

void CPUMonitor::reset() {
    previousSnapshot_.reset();
}

std::optional<fs::path> CPUMonitor::findCoretempPath() {
    const fs::path hwmonBase = "/sys/class/hwmon";
    if (!fs::exists(hwmonBase)) {
        return std::nullopt;
    }

    for (const auto& entry : fs::directory_iterator(hwmonBase)) {
        if (!entry.is_directory()) {
            continue;
        }

        fs::path nameFile = entry.path() / "name";
        if (fs::exists(nameFile)) {
            std::ifstream file(nameFile);
            std::string sensorName;
            if (file >> sensorName && sensorName == "coretemp") {
                fs::path inputPath = entry.path() / "temp1_input";
                if (fs::exists(inputPath)) {
                    return inputPath;
                }
            }
        }
    }

    return std::nullopt;
}

std::optional<double> CPUMonitor::getPackageTemperature() {
    if (!hasTempSensor_ || !tempFile_.is_open()) {
        return std::nullopt;
    }

    tempFile_.clear();
    tempFile_.seekg(0, std::ios::beg);

    long rawValue = 0;
    if (!(tempFile_ >> rawValue)) {
        return std::nullopt;
    }

    return static_cast<double>(rawValue) / 1000.0;
}

std::optional<CPUMonitor::CpuTimeSnapshot> CPUMonitor::readCpuTimeSnapshot() {
    if (!statFile_.is_open()) {
        statFile_.open("/proc/stat");
        if (!statFile_.is_open()) {
            return std::nullopt;
        }
    }

    statFile_.clear();
    statFile_.seekg(0, std::ios::beg);

    std::string line;
    if (!std::getline(statFile_, line)) {
        return std::nullopt;
    }

    std::istringstream ss(line);
    std::string cpuLabel;
    ss >> cpuLabel;

    if (cpuLabel != "cpu") {
        return std::nullopt;
    }

    uint64_t user = 0, nice = 0, system = 0, idle = 0, iowait = 0;
    uint64_t irq = 0, softirq = 0, steal = 0;

    if (!(ss >> user >> nice >> system >> idle >> iowait >> irq >> softirq >> steal)) {
        return std::nullopt;
    }

    uint64_t activeTime = user + nice + system + irq + softirq + steal;
    uint64_t idleTime = idle + iowait;
    uint64_t totalTime = activeTime + idleTime;

    return CpuTimeSnapshot{activeTime, totalTime};
}

std::optional<double> CPUMonitor::getCpuUsagePercentage() {
    auto currentSnapshot = readCpuTimeSnapshot();
    if (!currentSnapshot || !previousSnapshot_) {
        previousSnapshot_ = currentSnapshot;
        return std::nullopt;
    }

    uint64_t deltaActive = currentSnapshot->activeTime - previousSnapshot_->activeTime;
    uint64_t deltaTotal = currentSnapshot->totalTime - previousSnapshot_->totalTime;

    previousSnapshot_ = currentSnapshot;

    if (deltaTotal == 0) {
        return std::nullopt;
    }

    return (static_cast<double>(deltaActive) / static_cast<double>(deltaTotal)) * 100.0;
}