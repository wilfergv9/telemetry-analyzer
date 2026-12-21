#include "core/CsvSessionWriter.hpp"

#include <chrono>
#include <concepts>
#include <cstdint>
#include <ctime>
#include <iomanip>
#include <optional>
#include <ostream>
#include <sstream>
#include <system_error>

namespace {

// Writes the value formatted with fixed decimals, or nothing when there is no value (N/D)
void writeCsvField(std::ostream& out, const std::optional<double>& value, int decimals) {
    if (!value) return;
    out << std::fixed << std::setprecision(decimals) << *value;
}

// Same idea for integer values (writes base-10 integer or leaves empty when N/D)
template <std::integral IntType>
void writeCsvField(std::ostream& out, const std::optional<IntType>& value) {
    if (!value) return;
    out << *value;
}

}  // namespace

std::filesystem::path CsvSessionWriter::makeSessionPath(const std::filesystem::path& directory) {
    const auto now = std::chrono::system_clock::now();
    const std::time_t nowTime = std::chrono::system_clock::to_time_t(now);

    std::tm localTime{};
    localtime_r(&nowTime, &localTime);  // POSIX, thread-safe version of localtime

    std::ostringstream name;
    name << "session_" << std::put_time(&localTime, "%Y%m%d_%H%M%S");
    return directory / name.str();
}

bool CsvSessionWriter::open(const std::filesystem::path& sessionDirectory) {
    close();

    std::error_code ec;
    std::filesystem::create_directories(sessionDirectory, ec);
    if (ec) return false;

    sessionDir_ = sessionDirectory;
    samplesWritten_ = 0;
    totalWriteDuration_ = std::chrono::nanoseconds{0};
    maxWriteDuration_ = std::chrono::nanoseconds{0};

    file_.open(sessionDir_ / "samples.csv");
    if (!file_.is_open()) return false;

    file_ << "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,process_threads,process_rss_mb,"
             "gpu_usage_percent,gpu_temp_celsius,vram_used_mb,vram_used_percent,gpu_power_watts,gpu_clock_mhz,gpu_throttle_reasons,cpu_max_core_percent,"
             "swap_used_mb,swap_used_percent\n";
    file_.flush();
    return file_.good();
}

void CsvSessionWriter::writeSample(const TelemetrySample& sample) {
    if (!file_.is_open()) return;

    const auto writeStart = std::chrono::steady_clock::now();
    const auto timestampMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        sample.timestamp.time_since_epoch()).count();

    file_ << timestampMs << ',';
    writeCsvField(file_, sample.cpuUsagePercentage, 1);
    file_ << ',';
    writeCsvField(file_, sample.cpuTemperatureCelsius, 1);
    file_ << ',';
    writeCsvField(file_, sample.ramUsageMb, 0);
    file_ << ',';
    writeCsvField(file_, sample.ramUsagePercentage, 1);
    file_ << ',';
    writeCsvField(file_, sample.processThreads);
    file_ << ',';
    writeCsvField(file_, sample.processRssMb, 1);
    file_ << ',';
    writeCsvField(file_, sample.gpuUsagePercentage, 1);
    file_ << ',';
    writeCsvField(file_, sample.gpuTemperatureCelsius, 1);
    file_ << ',';
    writeCsvField(file_, sample.vramUsedMb, 0);
    file_ << ',';
    writeCsvField(file_, sample.vramUsagePercentage, 1);
    file_ << ',';
    writeCsvField(file_, sample.gpuPowerWatts, 1);
    file_ << ',';
    writeCsvField(file_, sample.gpuClockMhz);
    file_ << ',';
    writeCsvField(file_, sample.gpuThrottleReasons);
    file_ << ',';
    writeCsvField(file_, sample.cpuMaxCoreUsagePercentage, 1);
    file_ << ',';
    writeCsvField(file_, sample.swapUsageMb, 0);
    file_ << ',';
    writeCsvField(file_, sample.swapUsagePercentage, 1);
    file_ << '\n';

    // Flush after every sample: a killed monitor loses no data
    file_.flush();
    const auto writeDuration = std::chrono::duration_cast<std::chrono::nanoseconds>(
        std::chrono::steady_clock::now() - writeStart);

    ++samplesWritten_;
    totalWriteDuration_ += writeDuration;
    if (writeDuration > maxWriteDuration_) {
        maxWriteDuration_ = writeDuration;
    }
}

bool CsvSessionWriter::writeEvent(std::chrono::system_clock::time_point timestamp,
                                  const std::string& event,
                                  const std::string& details) {
    if (sessionDir_.empty()) return false;

    if (!eventsFile_.is_open()) {
        eventsFile_.open(sessionDir_ / "events.csv");
        if (!eventsFile_.is_open()) return false;
        eventsFile_ << "timestamp_ms,event,details\n";
    }

    const auto timestampMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        timestamp.time_since_epoch()).count();
    eventsFile_ << timestampMs << ',' << event << ',' << details << '\n';
    eventsFile_.flush();
    return eventsFile_.good();
}

bool CsvSessionWriter::writeMetadata(const SessionMetadata& metadata) const {
    if (sessionDir_.empty()) return false;
    return metadata.writeJson(sessionDir_ / "metadata.json");
}

void CsvSessionWriter::close() {
    if (file_.is_open()) {
        file_.flush();
        file_.close();
    }
    if (eventsFile_.is_open()) {
        eventsFile_.flush();
        eventsFile_.close();
    }
}

std::size_t CsvSessionWriter::samplesWritten() const {
    return samplesWritten_;
}

WriteTimingStats CsvSessionWriter::writeTimingStats() const {
    WriteTimingStats stats;
    stats.writeCount = samplesWritten_;
    if (samplesWritten_ == 0) {
        return stats;
    }

    stats.totalDurationUs = static_cast<double>(totalWriteDuration_.count()) / 1000.0;
    stats.avgDurationUs = stats.totalDurationUs / static_cast<double>(samplesWritten_);
    stats.maxDurationUs = static_cast<double>(maxWriteDuration_.count()) / 1000.0;
    return stats;
}