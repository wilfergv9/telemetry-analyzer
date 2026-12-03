#include "core/CsvSessionWriter.hpp"

#include <chrono>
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

// Same idea for integer values
void writeCsvField(std::ostream& out, const std::optional<uint32_t>& value) {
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
    name << "session_" << std::put_time(&localTime, "%Y%m%d_%H%M%S") << ".csv";
    return directory / name.str();
}

bool CsvSessionWriter::open(const std::filesystem::path& filePath) {
    if (filePath.has_parent_path()) {
        std::error_code ec;
        std::filesystem::create_directories(filePath.parent_path(), ec);
        if (ec) return false;
    }

    file_.open(filePath);
    if (!file_.is_open()) return false;

    file_ << "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,process_threads,process_rss_mb,"
             "gpu_usage_percent,gpu_temp_celsius,vram_used_mb,vram_used_percent,gpu_power_watts\n";
    file_.flush();
    samplesSinceFlush_ = 0;
    return true;
}

void CsvSessionWriter::writeSample(const TelemetrySample& sample) {
    if (!file_.is_open()) return;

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
    file_ << '\n';

    ++samplesSinceFlush_;
    if (samplesSinceFlush_ >= kFlushInterval) {
        file_.flush();
        samplesSinceFlush_ = 0;
    }
}

void CsvSessionWriter::close() {
    if (file_.is_open()) {
        file_.flush();
        file_.close();
    }
    samplesSinceFlush_ = 0;
}