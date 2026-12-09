#include "core/ProcessMonitor.hpp"

#include <array>
#include <cstddef>
#include <fstream>
#include <sstream>
#include <string_view>

std::optional<ProcessMetrics> ProcessMonitor::getMetrics(int pid) {
    std::ifstream file("/proc/" + std::to_string(pid) + "/status");
    if (!file.is_open()) {
        return std::nullopt;
    }

    ProcessMetrics metrics;
    metrics.pid = pid;

    bool hasName = false;
    bool hasState = false;
    bool hasThreads = false;
    bool hasRss = false;

    std::string line;
    while (std::getline(file, line)) {
        std::istringstream ss(line);
        std::string key;
        ss >> key;

        if (key == "Name:") {
            ss >> std::ws;                  // skip spaces after the key
            if (std::getline(ss, metrics.name) && !metrics.name.empty()) {
                hasName = true;
            }
        } else if (key == "State:") {
            if (ss >> metrics.state) {
                hasState = true;
            }
        } else if (key == "Threads:") {
            if (ss >> metrics.threads) {
                hasThreads = true;
            }
        } else if (key == "VmRSS:") {
            uint64_t value = 0;
            if (ss >> value) {
                metrics.rssKb = value;
                hasRss = true;
            }
        }

        if (hasName && hasState && hasThreads && hasRss) {
            break;
        }
    }

    if (!hasName || !hasState || !hasThreads) {
        return std::nullopt;
    }

    return metrics;
}

std::optional<std::string> ProcessMonitor::getExecutableName(int pid) {
    if (pid <= 0) {
        return std::nullopt;
    }

    std::ifstream file("/proc/" + std::to_string(pid) + "/cmdline", std::ios::binary);
    if (!file.is_open()) {
        return std::nullopt;
    }

    constexpr std::size_t kMaxCmdlineBytes = 4096;
    std::array<char, kMaxCmdlineBytes> buffer;
    file.read(buffer.data(), static_cast<std::streamsize>(buffer.size()));
    const std::streamsize bytesRead = file.gcount();
    if (file.bad() || bytesRead <= 0) {
        return std::nullopt;
    }

    const std::string_view raw(buffer.data(), static_cast<std::size_t>(bytesRead));
    const std::size_t nulPos = raw.find('\0');
    const std::string_view firstArg =
        (nulPos == std::string_view::npos) ? raw : raw.substr(0, nulPos);
    if (firstArg.empty()) {
        return std::nullopt;
    }

    const std::size_t sepPos = firstArg.find_last_of("/\\");
    const std::string_view fileName =
        (sepPos == std::string_view::npos) ? firstArg : firstArg.substr(sepPos + 1);
    if (fileName.empty()) {
        return std::nullopt;
    }

    return std::string(fileName);
}
