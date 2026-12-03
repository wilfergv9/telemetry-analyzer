#include "core/CsvSessionWriter.hpp"

#include <chrono>
#include <ctime>
#include <iomanip>
#include <optional>
#include <sstream>
#include <string>
#include <system_error>

namespace {

// Returns the value as text, or an empty string when there is no value (N/D)
std::string toCsvField(const std::optional<double>& value, int decimals) {
    if (!value) return "";
    std::ostringstream out;
    out << std::fixed << std::setprecision(decimals) << *value;
    return out.str();
}

// Same idea for integer values
std::string toCsvField(const std::optional<uint32_t>& value) {
    if (!value) return "";
    return std::to_string(*value);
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

    file_ << "timestamp_ms,cpu_usage_percent,cpu_temp_celsius,ram_used_mb,ram_used_percent,process_threads,process_rss_mb\n";
    file_.flush();
    return true;
}

void CsvSessionWriter::writeSample(const TelemetrySample& sample) {
    if (!file_.is_open()) return;

    const auto timestampMs = std::chrono::duration_cast<std::chrono::milliseconds>(
        sample.timestamp.time_since_epoch()).count();

    file_ << timestampMs << ','
          << toCsvField(sample.cpuUsagePercentage, 1) << ','
          << toCsvField(sample.cpuTemperatureCelsius, 1) << ','
          << toCsvField(sample.ramUsageMb, 0) << ','
          << toCsvField(sample.ramUsagePercentage, 1) << ','
          << toCsvField(sample.processThreads) << ','
          << toCsvField(sample.processRssMb, 1) << '\n';
    file_.flush();
}

void CsvSessionWriter::close() {
    if (file_.is_open()) file_.close();
}