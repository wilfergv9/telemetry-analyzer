#pragma once

#include <chrono>
#include <cstddef>
#include <filesystem>
#include <fstream>
#include <string>

#include "core/SessionMetadata.hpp"
#include "core/TelemetrySample.hpp"

struct WriteTimingStats {
    std::size_t writeCount{0};
    double totalDurationUs{0.0};
    double avgDurationUs{0.0};
    double maxDurationUs{0.0};
};

class CsvSessionWriter {
public:
    // Builds a session directory path like <directory>/session_YYYYMMDD_HHMMSS using local time
    static std::filesystem::path makeSessionPath(const std::filesystem::path& directory);

    // Creates sessionDirectory and opens <sessionDirectory>/samples.csv
    bool open(const std::filesystem::path& sessionDirectory);
    void writeSample(const TelemetrySample& sample);

    // Lazily creates <sessionDirectory>/events.csv on the first event and appends a row
    bool writeEvent(std::chrono::system_clock::time_point timestamp,
                    const std::string& event,
                    const std::string& details);

    // Writes <sessionDirectory>/metadata.json
    bool writeMetadata(const SessionMetadata& metadata) const;

    void close();

    std::size_t samplesWritten() const;
    WriteTimingStats writeTimingStats() const;

private:
    std::filesystem::path sessionDir_;
    std::ofstream file_;
    std::ofstream eventsFile_;
    std::size_t samplesWritten_{0};
    std::chrono::nanoseconds totalWriteDuration_{0};
    std::chrono::nanoseconds maxWriteDuration_{0};
};
