#pragma once

#include <cstddef>
#include <filesystem>
#include <fstream>

#include "core/TelemetrySample.hpp"

class CsvSessionWriter {
public:
    // Builds a path like <directory>/session_YYYYMMDD_HHMMSS.csv using the local time
    static std::filesystem::path makeSessionPath(const std::filesystem::path& directory);

    bool open(const std::filesystem::path& filePath);
    void writeSample(const TelemetrySample& sample);
    void close();

private:
    static constexpr std::size_t kFlushInterval = 10;

    std::ofstream file_;
    std::size_t samplesSinceFlush_{0};
};
