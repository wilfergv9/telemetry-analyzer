#include "core/SysfsGpuMonitor.hpp"

#include "core/NvidiaGpuMonitor.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <charconv>
#include <cmath>
#include <cstdlib>
#include <fstream>
#include <limits>
#include <string_view>
#include <system_error>
#include <tuple>
#include <utility>
#include <vector>

namespace {

constexpr double kBytesPerMib = 1024.0 * 1024.0;
constexpr double kMicrowattsPerWatt = 1'000'000.0;
constexpr double kMicrojoulesPerJoule = 1'000'000.0;
constexpr double kMillidegreesPerCelsius = 1000.0;
constexpr std::uint64_t kHzPerMhz = 1'000'000ULL;

std::string trimCopy(std::string_view text) {
    const auto first = text.find_first_not_of(" \t\r\n");
    if (first == std::string_view::npos) {
        return {};
    }
    const auto last = text.find_last_not_of(" \t\r\n");
    return std::string(text.substr(first, last - first + 1));
}

std::string toLowerAscii(std::string_view text) {
    std::string out;
    out.reserve(text.size());
    for (unsigned char ch : text) {
        out.push_back(static_cast<char>(std::tolower(ch)));
    }
    return out;
}

std::optional<std::string> readFirstLineTrimmed(const std::filesystem::path& path) {
    std::ifstream file(path);
    if (!file.is_open()) {
        return std::nullopt;
    }
    std::string line;
    if (!std::getline(file, line)) {
        return std::nullopt;
    }
    std::string trimmed = trimCopy(line);
    if (trimmed.empty()) {
        return std::nullopt;
    }
    return trimmed;
}

std::optional<std::uint64_t> readUint64File(const std::filesystem::path& path) {
    const auto text = readFirstLineTrimmed(path);
    if (!text) {
        return std::nullopt;
    }
    std::uint64_t value = 0;
    const char* begin = text->data();
    const char* end = text->data() + text->size();
    const auto [ptr, ec] = std::from_chars(begin, end, value);
    if (ec != std::errc{} || ptr != end) {
        return std::nullopt;
    }
    return value;
}

std::optional<std::int64_t> readInt64File(const std::filesystem::path& path) {
    const auto text = readFirstLineTrimmed(path);
    if (!text) {
        return std::nullopt;
    }
    std::int64_t value = 0;
    const char* begin = text->data();
    const char* end = text->data() + text->size();
    const auto [ptr, ec] = std::from_chars(begin, end, value);
    if (ec != std::errc{} || ptr != end) {
        return std::nullopt;
    }
    return value;
}

bool parseCardDirectoryIndex(std::string_view name, int& indexOut) {
    if (name.size() <= 4 || name.substr(0, 4) != "card") {
        return false;
    }
    const std::string_view digits = name.substr(4);
    for (unsigned char ch : digits) {
        if (!std::isdigit(ch)) {
            return false;
        }
    }
    int parsed = 0;
    const auto [ptr, ec] = std::from_chars(digits.data(), digits.data() + digits.size(), parsed);
    if (ec != std::errc{} || ptr != digits.data() + digits.size() || parsed < 0) {
        return false;
    }
    indexOut = parsed;
    return true;
}

std::string stripHexPrefixLower(std::string_view text) {
    std::string lower = toLowerAscii(trimCopy(text));
    if (lower.rfind("0x", 0) == 0) {
        lower.erase(0, 2);
    }
    return lower;
}

std::optional<std::string> detectDriverName(const std::filesystem::path& devicePath,
                                            std::string_view vendor) {
    std::error_code ec;
    const auto driverLink = devicePath / "driver";
    if (std::filesystem::is_symlink(driverLink, ec)) {
        const auto target = std::filesystem::read_symlink(driverLink, ec);
        if (!ec && !target.filename().empty()) {
            return target.filename().string();
        }
    }

    std::ifstream uevent(devicePath / "uevent");
    if (uevent.is_open()) {
        std::string line;
        while (std::getline(uevent, line)) {
            const std::string trimmed = trimCopy(line);
            if (trimmed.rfind("DRIVER=", 0) == 0 && trimmed.size() > 7) {
                return trimmed.substr(7);
            }
        }
    }

    if (vendor == "amd") {
        return std::string("amdgpu");
    }
    if (vendor == "intel") {
        return std::string("i915");
    }
    return std::nullopt;
}

std::optional<std::filesystem::path> findFirstHwmonDir(const std::filesystem::path& devicePath) {
    const auto hwmonBase = devicePath / "hwmon";
    std::error_code ec;
    if (!std::filesystem::is_directory(hwmonBase, ec)) {
        return std::nullopt;
    }

    std::vector<std::filesystem::path> dirs;
    for (const auto& entry : std::filesystem::directory_iterator(hwmonBase, ec)) {
        if (ec) {
            break;
        }
        std::error_code dirEc;
        if (entry.is_directory(dirEc) &&
            entry.path().filename().string().rfind("hwmon", 0) == 0) {
            dirs.push_back(entry.path());
        }
    }
    if (dirs.empty()) {
        return std::nullopt;
    }
    std::sort(dirs.begin(), dirs.end());
    return dirs.front();
}

std::optional<std::uint64_t> readIntelIdleResidencyMs(const std::filesystem::path& cardPath) {
    const auto i915Gt0 = cardPath / "gt" / "gt0";
    if (const auto enableVal = readUint64File(i915Gt0 / "rc6_enable")) {
        if (*enableVal == 0) {
            return std::nullopt;
        }
    }
    if (const auto rc6 = readUint64File(i915Gt0 / "rc6_residency_ms")) {
        return rc6;
    }
    if (const auto xeIdle = readUint64File(
            cardPath / "device" / "tile0" / "gt0" / "gtidle" / "idle_residency_ms")) {
        return xeIdle;
    }
    if (const auto legacyRc6 = readUint64File(cardPath / "power" / "rc6_residency_ms")) {
        return legacyRc6;
    }
    return std::nullopt;
}

std::optional<unsigned int> parseAmdDpmActiveClockMhz(const std::filesystem::path& dpmPath) {
    std::ifstream file(dpmPath);
    if (!file.is_open()) {
        return std::nullopt;
    }

    std::string line;
    while (std::getline(file, line)) {
        if (line.find('*') == std::string::npos) {
            continue;
        }
        const std::string lower = toLowerAscii(line);
        const std::size_t mhzPos = lower.find("mhz");
        if (mhzPos == std::string::npos) {
            continue;
        }
        std::size_t start = mhzPos;
        while (start > 0 && std::isdigit(static_cast<unsigned char>(lower[start - 1]))) {
            --start;
        }
        if (start == mhzPos) {
            continue;
        }
        unsigned int mhz = 0;
        const auto [ptr, ec] =
            std::from_chars(lower.data() + start, lower.data() + mhzPos, mhz);
        if (ec == std::errc{} && ptr == lower.data() + mhzPos && mhz > 0) {
            return mhz;
        }
    }
    return std::nullopt;
}

class AutoGpuMonitor : public IGpuMonitor {
public:
    AutoGpuMonitor(std::string vendorPref, std::string cardPref)
        : vendorPref_(toLowerAscii(trimCopy(vendorPref))),
          cardPref_(trimCopy(cardPref)) {}

    bool initialize() override {
        if (active_) {
            return true;
        }

        const bool allowNvidia =
            (vendorPref_.empty() || vendorPref_ == "auto" || vendorPref_ == "nvidia") &&
            cardPref_.empty();
        if (allowNvidia) {
            auto nvidia = std::make_unique<NvidiaGpuMonitor>();
            if (nvidia->initialize()) {
                active_ = std::move(nvidia);
                return true;
            }
            if (vendorPref_ == "nvidia") {
                return false;
            }
        } else if (vendorPref_ == "nvidia" && !cardPref_.empty()) {
            // NvidiaGpuMonitor uses NVML index 0 rather than DRM card names
            auto nvidia = std::make_unique<NvidiaGpuMonitor>();
            if (nvidia->initialize()) {
                active_ = std::move(nvidia);
                return true;
            }
            return false;
        }

        SysfsGpuVendorFilter filter = SysfsGpuVendorFilter::Any;
        if (vendorPref_ == "amd") {
            filter = SysfsGpuVendorFilter::AmdOnly;
        } else if (vendorPref_ == "intel") {
            filter = SysfsGpuVendorFilter::IntelOnly;
        } else if (!vendorPref_.empty() && vendorPref_ != "auto" && vendorPref_ != "sysfs") {
            return false;
        }

        auto sysfs = std::make_unique<SysfsGpuMonitor>(
            "/sys/class/drm", filter, cardPref_);
        if (sysfs->initialize()) {
            active_ = std::move(sysfs);
            return true;
        }
        return false;
    }

    void reset() override {
        if (active_) {
            active_->reset();
        }
    }

    std::optional<GpuInfo> getDeviceInfo() const override {
        return active_ ? active_->getDeviceInfo() : std::nullopt;
    }

    std::optional<GpuMetrics> getMetrics() override {
        return active_ ? active_->getMetrics() : std::nullopt;
    }

private:
    std::string vendorPref_;
    std::string cardPref_;
    std::unique_ptr<IGpuMonitor> active_;
};

}  // namespace

SysfsGpuMonitor::SysfsGpuMonitor(
    std::filesystem::path drmRoot,
    SysfsGpuVendorFilter vendorFilter,
    std::string preferredCard,
    std::filesystem::path moduleRoot,
    SteadyClockFn clockFn)
    : drmRoot_(std::move(drmRoot)),
      vendorFilter_(vendorFilter),
      preferredCard_(trimCopy(preferredCard)),
      moduleRoot_(std::move(moduleRoot)),
      clockFn_(std::move(clockFn)) {}

bool SysfsGpuMonitor::initialize() {
    if (isInitialized_) {
        return true;
    }

    std::error_code ec;
    if (!std::filesystem::is_directory(drmRoot_, ec)) {
        return false;
    }

    struct Candidate {
        int cardIndex{0};
        std::string cardName;
        std::filesystem::path cardPath;
        std::filesystem::path devicePath;
        std::string vendor;
        std::optional<std::uint64_t> vramBytes;
    };

    std::vector<Candidate> candidates;
    for (const auto& entry : std::filesystem::directory_iterator(drmRoot_, ec)) {
        if (ec) {
            break;
        }
        std::error_code dirEc;
        if (!entry.is_directory(dirEc)) {
            continue;
        }
        const std::string dirName = entry.path().filename().string();
        int cardIndex = 0;
        if (!parseCardDirectoryIndex(dirName, cardIndex)) {
            continue;
        }
        if (!preferredCard_.empty() && dirName != preferredCard_) {
            continue;
        }

        const auto devPath = entry.path() / "device";
        const auto rawVendor = readFirstLineTrimmed(devPath / "vendor");
        if (!rawVendor) {
            continue;
        }
        const std::string vendorHex = stripHexPrefixLower(*rawVendor);
        std::string vendorName;
        if (vendorHex == "1002") {
            if (vendorFilter_ == SysfsGpuVendorFilter::IntelOnly) {
                continue;
            }
            vendorName = "amd";
        } else if (vendorHex == "8086") {
            if (vendorFilter_ == SysfsGpuVendorFilter::AmdOnly) {
                continue;
            }
            vendorName = "intel";
        } else {
            continue;
        }

        Candidate cand;
        cand.cardIndex = cardIndex;
        cand.cardName = dirName;
        cand.cardPath = entry.path();
        cand.devicePath = devPath;
        cand.vendor = std::move(vendorName);
        if (const auto vram = readUint64File(devPath / "mem_info_vram_total")) {
            if (*vram > 0) {
                cand.vramBytes = *vram;
            }
        }
        candidates.push_back(std::move(cand));
    }

    if (candidates.empty()) {
        return false;
    }

    // Prefer discrete GPUs with dedicated VRAM, higher VRAM capacity, AMD over integrated Intel, and lower card index
    const auto bestIt = std::max_element(
        candidates.begin(),
        candidates.end(),
        [](const Candidate& a, const Candidate& b) {
            const auto scoreA = std::make_tuple(
                a.vramBytes.has_value(),
                a.vramBytes.value_or(0),
                a.vendor == "amd" ? 1 : 0,
                -a.cardIndex);
            const auto scoreB = std::make_tuple(
                b.vramBytes.has_value(),
                b.vramBytes.value_or(0),
                b.vendor == "amd" ? 1 : 0,
                -b.cardIndex);
            return scoreA < scoreB;
        });

    cardName_ = bestIt->cardName;
    cardPath_ = bestIt->cardPath;
    devicePath_ = bestIt->devicePath;
    hwmonPath_ = findFirstHwmonDir(devicePath_);

    GpuInfo info;
    info.vendor = bestIt->vendor;

    if (const auto prod = readFirstLineTrimmed(devicePath_ / "product_name")) {
        info.name = *prod;
    } else if (const auto label = readFirstLineTrimmed(devicePath_ / "label")) {
        info.name = *label;
    } else {
        const auto devIdRaw = readFirstLineTrimmed(devicePath_ / "device");
        const std::string prefix = (info.vendor == "amd") ? "AMD GPU" : "Intel GPU";
        const std::string vendorId = (info.vendor == "amd") ? "1002" : "8086";
        if (devIdRaw) {
            info.name = prefix + " [" + vendorId + ":" + stripHexPrefixLower(*devIdRaw) + "]";
        } else {
            info.name = prefix;
        }
    }

    if (const auto drvName = detectDriverName(devicePath_, info.vendor)) {
        if (const auto modVer = readFirstLineTrimmed(moduleRoot_ / *drvName / "version")) {
            info.driverVersion = *modVer;
        } else {
            info.driverVersion = *drvName + " (in-kernel)";
        }
    }

    if (bestIt->vramBytes) {
        info.vramTotalMb = static_cast<double>(*bestIt->vramBytes) / kBytesPerMib;
    }

    deviceInfo_ = std::move(info);
    reset();
    isInitialized_ = true;
    return true;
}

void SysfsGpuMonitor::reset() {
    prevIdleResidencyMs_.reset();
    prevIdleSampleTime_ = {};
    prevEnergyMicrojoules_.reset();
    prevEnergySampleTime_ = {};
}

std::optional<GpuInfo> SysfsGpuMonitor::getDeviceInfo() const {
    if (!isInitialized_) {
        return std::nullopt;
    }
    return deviceInfo_;
}

std::optional<double> SysfsGpuMonitor::readUsagePercent() {
    if (const auto busy = readUint64File(devicePath_ / "gpu_busy_percent")) {
        return std::clamp(static_cast<double>(*busy), 0.0, 100.0);
    }

    if (deviceInfo_.vendor == "intel") {
        const auto idleMs = readIntelIdleResidencyMs(cardPath_);
        if (!idleMs) {
            return std::nullopt;
        }
        const auto now = clockFn_();
        if (!prevIdleResidencyMs_ || *idleMs < *prevIdleResidencyMs_) {
            prevIdleResidencyMs_ = *idleMs;
            prevIdleSampleTime_ = now;
            return std::nullopt;
        }

        const double wallDeltaMs =
            std::chrono::duration<double, std::milli>(now - prevIdleSampleTime_).count();
        prevIdleSampleTime_ = now;
        const std::uint64_t deltaIdleMs = *idleMs - *prevIdleResidencyMs_;
        prevIdleResidencyMs_ = *idleMs;

        if (wallDeltaMs <= 0.0 || !std::isfinite(wallDeltaMs)) {
            return std::nullopt;
        }
        const double idleFrac =
            std::clamp(static_cast<double>(deltaIdleMs) / wallDeltaMs, 0.0, 1.0);
        return std::clamp((1.0 - idleFrac) * 100.0, 0.0, 100.0);
    }

    return std::nullopt;
}

std::optional<double> SysfsGpuMonitor::readTemperatureCelsius() const {
    if (!hwmonPath_) {
        return std::nullopt;
    }

    std::error_code ec;
    int bestRank = -1;
    std::optional<double> bestTemp;

    for (const auto& entry : std::filesystem::directory_iterator(*hwmonPath_, ec)) {
        if (ec) {
            break;
        }
        const std::string fname = entry.path().filename().string();
        if (fname.rfind("temp", 0) != 0 || fname.size() <= 10 ||
            fname.substr(fname.size() - 6) != "_input") {
            continue;
        }

        const auto milliDeg = readInt64File(entry.path());
        if (!milliDeg || *milliDeg <= 0) {
            continue;
        }

        const std::string prefix = fname.substr(0, fname.size() - 6);
        const auto rawLabel = readFirstLineTrimmed(*hwmonPath_ / (prefix + "_label"));
        const std::string label = rawLabel ? toLowerAscii(*rawLabel) : std::string{};

        int rank = 1;
        if (label == "edge" || label == "pkg" || label == "gpu") {
            rank = 3;
        } else if (label == "junction" || label == "hotspot" || label == "mem") {
            rank = 0;
        } else if (fname == "temp1_input") {
            rank = 2;
        }

        if (rank > bestRank) {
            bestRank = rank;
            bestTemp = static_cast<double>(*milliDeg) / kMillidegreesPerCelsius;
        }
    }

    return bestTemp;
}

std::optional<double> SysfsGpuMonitor::readPowerWatts() {
    if (!hwmonPath_) {
        return std::nullopt;
    }

    if (const auto avgUw = readUint64File(*hwmonPath_ / "power1_average")) {
        return static_cast<double>(*avgUw) / kMicrowattsPerWatt;
    }
    if (const auto inUw = readUint64File(*hwmonPath_ / "power1_input")) {
        return static_cast<double>(*inUw) / kMicrowattsPerWatt;
    }

    if (const auto energyUj = readUint64File(*hwmonPath_ / "energy1_input")) {
        const auto now = clockFn_();
        if (!prevEnergyMicrojoules_ || *energyUj < *prevEnergyMicrojoules_) {
            prevEnergyMicrojoules_ = *energyUj;
            prevEnergySampleTime_ = now;
            return std::nullopt;
        }
        const double wallDeltaSec =
            std::chrono::duration<double>(now - prevEnergySampleTime_).count();
        prevEnergySampleTime_ = now;
        const std::uint64_t deltaUj = *energyUj - *prevEnergyMicrojoules_;
        prevEnergyMicrojoules_ = *energyUj;
        if (wallDeltaSec <= 0.0 || !std::isfinite(wallDeltaSec)) {
            return std::nullopt;
        }
        return (static_cast<double>(deltaUj) / kMicrojoulesPerJoule) / wallDeltaSec;
    }

    return std::nullopt;
}

std::optional<unsigned int> SysfsGpuMonitor::readClockMhz() const {
    if (deviceInfo_.vendor == "amd") {
        if (hwmonPath_) {
            // Prefer freq*_label == "sclk", falling back to freq1_input (values in Hz)
            for (int idx = 1; idx <= 4; ++idx) {
                const std::string base = "freq" + std::to_string(idx);
                const auto label = readFirstLineTrimmed(*hwmonPath_ / (base + "_label"));
                if (label && toLowerAscii(*label) != "sclk") {
                    continue;
                }
                if (const auto hz = readUint64File(*hwmonPath_ / (base + "_input"))) {
                    const std::uint64_t mhz = *hz / kHzPerMhz;
                    if (mhz <= std::numeric_limits<unsigned int>::max()) {
                        return static_cast<unsigned int>(mhz);
                    }
                }
            }
        }
        return parseAmdDpmActiveClockMhz(devicePath_ / "pp_dpm_sclk");
    }

    if (deviceInfo_.vendor == "intel") {
        const std::array<std::filesystem::path, 6> freqPaths = {
            cardPath_ / "gt" / "gt0" / "rps_act_freq_mhz",
            cardPath_ / "device" / "tile0" / "gt0" / "freq0" / "act_freq",
            cardPath_ / "gt_act_freq_mhz",
            cardPath_ / "gt" / "gt0" / "rps_cur_freq_mhz",
            cardPath_ / "device" / "tile0" / "gt0" / "freq0" / "cur_freq",
            cardPath_ / "gt_cur_freq_mhz",
        };
        bool sawZero = false;
        for (const auto& path : freqPaths) {
            if (const auto val = readUint64File(path)) {
                if (*val > 0 && *val <= std::numeric_limits<unsigned int>::max()) {
                    return static_cast<unsigned int>(*val);
                }
                if (*val == 0) {
                    sawZero = true;
                }
            }
        }
        if (sawZero) {
            return 0u;
        }
    }

    return std::nullopt;
}

std::optional<GpuMetrics> SysfsGpuMonitor::getMetrics() {
    if (!isInitialized_) {
        return std::nullopt;
    }

    GpuMetrics metrics;
    metrics.usagePercentage = readUsagePercent();
    metrics.temperatureCelsius = readTemperatureCelsius();

    const auto usedBytes = readUint64File(devicePath_ / "mem_info_vram_used");
    const auto totalBytes = readUint64File(devicePath_ / "mem_info_vram_total");
    if (usedBytes && totalBytes && *totalBytes > 0) {
        metrics.vramUsedMb = static_cast<double>(*usedBytes) / kBytesPerMib;
        metrics.vramTotalMb = static_cast<double>(*totalBytes) / kBytesPerMib;
        metrics.vramUsagePercentage =
            static_cast<double>(*usedBytes) * 100.0 / static_cast<double>(*totalBytes);
    }

    metrics.powerWatts = readPowerWatts();
    metrics.clockMhz = readClockMhz();
    // gpu_throttle_reasons is strictly an NVML bitmask channel; keep nullopt on DRM/sysfs GPUs
    metrics.throttleReasons = std::nullopt;
    return metrics;
}

std::unique_ptr<IGpuMonitor> createDefaultGpuMonitor() {
    const char* rawVendor = std::getenv("TELEMETRY_GPU_VENDOR");
    const char* rawCard = std::getenv("TELEMETRY_DRM_CARD");
    return std::make_unique<AutoGpuMonitor>(
        rawVendor ? std::string(rawVendor) : std::string{},
        rawCard ? std::string(rawCard) : std::string{});
}
