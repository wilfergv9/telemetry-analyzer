#include "core/CPUMonitor.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <charconv>
#include <fstream>
#include <sstream>
#include <string_view>
#include <system_error>
#include <utility>

namespace fs = std::filesystem;

namespace {

constexpr std::size_t kMaxSupportedCores = 2048;

std::string trimCopy(std::string_view sv) {
    const auto first = sv.find_first_not_of(" \t\r\n");
    if (first == std::string_view::npos) {
        return {};
    }
    const auto last = sv.find_last_not_of(" \t\r\n");
    return std::string(sv.substr(first, last - first + 1));
}

std::optional<int> parseTempChannelIndex(std::string_view filename) {
    // Matches "temp<N>_input"
    constexpr std::string_view kPrefix = "temp";
    constexpr std::string_view kSuffix = "_input";
    if (filename.size() <= kPrefix.size() + kSuffix.size() ||
        filename.substr(0, kPrefix.size()) != kPrefix ||
        filename.substr(filename.size() - kSuffix.size()) != kSuffix) {
        return std::nullopt;
    }
    const std::string_view digits =
        filename.substr(kPrefix.size(), filename.size() - kPrefix.size() - kSuffix.size());
    int index = 0;
    const auto [ptr, ec] = std::from_chars(digits.data(), digits.data() + digits.size(), index);
    if (ec != std::errc{} || ptr != digits.data() + digits.size() || index <= 0) {
        return std::nullopt;
    }
    return index;
}

std::optional<fs::path> selectTempInputForHwmon(const fs::path& hwmonDir,
                                                std::string_view driverName) {
    struct Channel {
        int index{0};
        fs::path inputPath;
        std::string label;
    };

    std::vector<Channel> channels;
    std::error_code ec;
    for (const auto& entry : fs::directory_iterator(hwmonDir, ec)) {
        if (ec) {
            break;
        }
        const std::string fname = entry.path().filename().string();
        const auto idxOpt = parseTempChannelIndex(fname);
        if (!idxOpt) {
            continue;
        }
        std::string label;
        const fs::path labelPath = hwmonDir / ("temp" + std::to_string(*idxOpt) + "_label");
        if (fs::exists(labelPath, ec) && !ec) {
            std::ifstream labelFile(labelPath);
            std::string rawLabel;
            if (std::getline(labelFile, rawLabel)) {
                label = trimCopy(rawLabel);
            }
        }
        channels.push_back(Channel{*idxOpt, entry.path(), std::move(label)});
    }

    if (channels.empty()) {
        return std::nullopt;
    }

    std::sort(channels.begin(), channels.end(), [](const Channel& a, const Channel& b) {
        return a.index < b.index;
    });

    if (driverName == "k10temp" || driverName == "zenpower") {
        // Prefer Tdie (true die temperature without offset) when exposed, then Tctl
        for (const auto& ch : channels) {
            if (ch.label == "Tdie") {
                return ch.inputPath;
            }
        }
        for (const auto& ch : channels) {
            if (ch.label == "Tctl") {
                return ch.inputPath;
            }
        }
    } else if (driverName == "coretemp") {
        for (const auto& ch : channels) {
            if (ch.label == "Package id 0") {
                return ch.inputPath;
            }
        }
    }

    for (const auto& ch : channels) {
        if (ch.index == 1) {
            return ch.inputPath;
        }
    }
    return channels.front().inputPath;
}

}  // namespace

CPUMonitor::CPUMonitor(fs::path procStatPath, fs::path hwmonBasePath)
    : procStatPath_(std::move(procStatPath)), hwmonBasePath_(std::move(hwmonBasePath)) {}

bool CPUMonitor::initialize() {
    statFile_.close();
    statFile_.clear();
    statFile_.open(procStatPath_);

    tempFile_.close();
    tempFile_.clear();
    hasTempSensor_ = false;
    tempSensorDriver_.reset();

    auto foundOpt = findCpuTempPath();
    if (foundOpt) {
        tempFile_.open(foundOpt->first);
        if (tempFile_.is_open()) {
            hasTempSensor_ = true;
            tempSensorDriver_ = foundOpt->second;
        }
    }

    reset();
    return statFile_.is_open();
}

void CPUMonitor::reset() {
    previousSnapshot_.reset();
}

std::optional<std::string> CPUMonitor::tempSensorDriver() const {
    return tempSensorDriver_;
}

std::optional<std::pair<fs::path, std::string>> CPUMonitor::findCpuTempPath() const {
    std::error_code ec;
    if (!fs::exists(hwmonBasePath_, ec) || ec) {
        return std::nullopt;
    }

    std::vector<fs::path> hwmonDirs;
    for (const auto& entry : fs::directory_iterator(hwmonBasePath_, ec)) {
        if (ec) {
            break;
        }
        std::error_code dirEc;
        if (entry.is_directory(dirEc) && !dirEc) {
            hwmonDirs.push_back(entry.path());
        }
    }
    std::sort(hwmonDirs.begin(), hwmonDirs.end());

    constexpr std::array<std::string_view, 3> kSupportedDrivers = {
        "coretemp",
        "k10temp",
        "zenpower",
    };

    for (const std::string_view wantedDriver : kSupportedDrivers) {
        for (const auto& dir : hwmonDirs) {
            const fs::path nameFile = dir / "name";
            if (!fs::exists(nameFile, ec) || ec) {
                continue;
            }
            std::ifstream file(nameFile);
            std::string rawName;
            if (!std::getline(file, rawName)) {
                continue;
            }
            const std::string sensorName = trimCopy(rawName);
            if (sensorName != wantedDriver) {
                continue;
            }
            if (const auto inputOpt = selectTempInputForHwmon(dir, wantedDriver)) {
                return std::make_pair(*inputOpt, sensorName);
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

std::optional<CPUMonitor::ProcStatSnapshot> CPUMonitor::readProcStatSnapshot() {
    if (!statFile_.is_open()) {
        statFile_.open(procStatPath_);
        if (!statFile_.is_open()) {
            return std::nullopt;
        }
    }

    statFile_.clear();
    statFile_.seekg(0, std::ios::beg);

    auto parseTimes = [](std::istringstream& ss) -> std::optional<CpuTimeSnapshot> {
        uint64_t user = 0, nice = 0, system = 0, idle = 0, iowait = 0;
        uint64_t irq = 0, softirq = 0, steal = 0;
        if (!(ss >> user >> nice >> system >> idle >> iowait >> irq >> softirq >> steal)) {
            return std::nullopt;
        }
        const uint64_t activeTime = user + nice + system + irq + softirq + steal;
        const uint64_t idleTime = idle + iowait;
        return CpuTimeSnapshot{activeTime, activeTime + idleTime};
    };

    std::string line;
    if (!std::getline(statFile_, line)) {
        return std::nullopt;
    }

    std::istringstream aggStream(line);
    std::string cpuLabel;
    aggStream >> cpuLabel;
    if (cpuLabel != "cpu") {
        return std::nullopt;
    }

    const auto aggOpt = parseTimes(aggStream);
    if (!aggOpt) {
        return std::nullopt;
    }

    ProcStatSnapshot snapshot;
    snapshot.aggregate = *aggOpt;

    while (std::getline(statFile_, line)) {
        if (line.size() < 4 || line.compare(0, 3, "cpu") != 0 ||
            !std::isdigit(static_cast<unsigned char>(line[3]))) {
            break;
        }

        std::istringstream coreStream(line);
        std::string coreLabel;
        coreStream >> coreLabel;
        const std::string_view digits(coreLabel.data() + 3, coreLabel.size() - 3);
        std::size_t coreId = 0;
        const auto [ptr, ec] =
            std::from_chars(digits.data(), digits.data() + digits.size(), coreId);
        if (ec != std::errc{} || ptr != digits.data() + digits.size() ||
            coreId >= kMaxSupportedCores) {
            continue;
        }

        const auto coreOpt = parseTimes(coreStream);
        if (!coreOpt) {
            continue;
        }
        if (snapshot.perCore.size() <= coreId) {
            snapshot.perCore.resize(coreId + 1);
        }
        snapshot.perCore[coreId] = *coreOpt;
    }

    return snapshot;
}

CpuUsageMetrics CPUMonitor::getUsageMetrics() {
    CpuUsageMetrics result;
    auto currentOpt = readProcStatSnapshot();
    if (!currentOpt || !previousSnapshot_) {
        previousSnapshot_ = std::move(currentOpt);
        return result;
    }

    auto computeDeltaPct = [](const CpuTimeSnapshot& prev,
                              const CpuTimeSnapshot& curr) -> std::optional<double> {
        if (curr.activeTime < prev.activeTime || curr.totalTime < prev.totalTime) {
            return std::nullopt;
        }
        const uint64_t deltaActive = curr.activeTime - prev.activeTime;
        const uint64_t deltaTotal = curr.totalTime - prev.totalTime;
        if (deltaTotal == 0) {
            return std::nullopt;
        }
        const double rawPct =
            (static_cast<double>(deltaActive) / static_cast<double>(deltaTotal)) * 100.0;
        return std::clamp(rawPct, 0.0, 100.0);
    };

    result.totalUsagePercent = computeDeltaPct(previousSnapshot_->aggregate, currentOpt->aggregate);

    const std::size_t sharedCores =
        std::min(previousSnapshot_->perCore.size(), currentOpt->perCore.size());
    result.perCoreUsagePercent.reserve(sharedCores);
    double maxCore = 0.0;
    bool hasAnyCore = false;
    for (std::size_t coreId = 0; coreId < sharedCores; ++coreId) {
        const auto& prevCore = previousSnapshot_->perCore[coreId];
        const auto& currCore = currentOpt->perCore[coreId];
        if (!prevCore || !currCore) {
            continue;
        }
        if (const auto pctOpt = computeDeltaPct(*prevCore, *currCore)) {
            result.perCoreUsagePercent.push_back(*pctOpt);
            if (!hasAnyCore || *pctOpt > maxCore) {
                maxCore = *pctOpt;
                hasAnyCore = true;
            }
        }
    }
    if (hasAnyCore) {
        result.maxCoreUsagePercent = maxCore;
    }

    previousSnapshot_ = std::move(currentOpt);
    return result;
}

std::optional<double> CPUMonitor::getCpuUsagePercentage() {
    return getUsageMetrics().totalUsagePercent;
}
