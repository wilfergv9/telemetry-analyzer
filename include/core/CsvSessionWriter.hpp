#pragma once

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
    std::ofstream file_;
};
