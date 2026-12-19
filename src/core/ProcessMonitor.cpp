#include "core/ProcessMonitor.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <cstddef>
#include <fstream>
#include <sstream>
#include <string_view>
#include <sys/resource.h>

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

std::optional<std::string> ProcessMonitor::getEnvironmentValue(int pid, std::string_view key) {
    if (pid <= 0 || key.empty() ||
        key.find('=') != std::string_view::npos ||
        key.find('\0') != std::string_view::npos) {
        return std::nullopt;
    }

    std::ifstream file("/proc/" + std::to_string(pid) + "/environ", std::ios::binary);
    if (!file.is_open()) {
        return std::nullopt;
    }

    constexpr std::size_t kMaxEnvironBytes = 256 * 1024;
    constexpr std::size_t kChunkBytes = 4096;
    std::string raw;
    std::array<char, kChunkBytes> chunk;

    while (raw.size() < kMaxEnvironBytes) {
        const std::size_t remaining = kMaxEnvironBytes - raw.size();
        const std::size_t toRead = std::min(chunk.size(), remaining);
        file.read(chunk.data(), static_cast<std::streamsize>(toRead));
        const std::streamsize bytesRead = file.gcount();
        if (file.bad()) {
            return std::nullopt;
        }
        if (bytesRead <= 0) {
            break;
        }
        raw.append(chunk.data(), static_cast<std::size_t>(bytesRead));
        if (file.eof()) {
            break;
        }
    }

    if (raw.empty()) {
        return std::nullopt;
    }

    std::size_t entryStart = 0;
    while (entryStart < raw.size()) {
        const std::size_t nulPos = raw.find('\0', entryStart);
        const std::size_t entryEnd = (nulPos == std::string::npos) ? raw.size() : nulPos;
        const std::string_view entry(raw.data() + entryStart, entryEnd - entryStart);

        const std::size_t eqPos = entry.find('=');
        if (eqPos != std::string_view::npos && entry.substr(0, eqPos) == key) {
            return std::string(entry.substr(eqPos + 1));
        }

        if (nulPos == std::string::npos) {
            break;
        }
        entryStart = nulPos + 1;
    }

    return std::nullopt;
}

SelfResourceSnapshot ProcessMonitor::captureSelfResourceUsage() {
    SelfResourceSnapshot snapshot;

    struct rusage usage{};
    if (::getrusage(RUSAGE_SELF, &usage) == 0) {
        snapshot.userCpuMs =
            static_cast<double>(usage.ru_utime.tv_sec) * 1000.0 +
            static_cast<double>(usage.ru_utime.tv_usec) / 1000.0;
        snapshot.systemCpuMs =
            static_cast<double>(usage.ru_stime.tv_sec) * 1000.0 +
            static_cast<double>(usage.ru_stime.tv_usec) / 1000.0;
        if (usage.ru_maxrss > 0) {
            snapshot.peakRssMb = static_cast<double>(usage.ru_maxrss) / 1024.0;
        }
    }

    std::ifstream file("/proc/self/status");
    if (file.is_open()) {
        std::string line;
        bool hasRss = false;
        bool hasHwm = snapshot.peakRssMb.has_value();
        while (std::getline(file, line)) {
            std::istringstream ss(line);
            std::string key;
            ss >> key;
            if (key == "VmRSS:") {
                uint64_t valueKb = 0;
                if (ss >> valueKb) {
                    snapshot.rssMb = static_cast<double>(valueKb) / 1024.0;
                    hasRss = true;
                }
            } else if (!hasHwm && key == "VmHWM:") {
                uint64_t valueKb = 0;
                if (ss >> valueKb) {
                    snapshot.peakRssMb = static_cast<double>(valueKb) / 1024.0;
                    hasHwm = true;
                }
            }
            if (hasRss && hasHwm) {
                break;
            }
        }
    }

    return snapshot;
}

SelfResourceDelta ProcessMonitor::computeSelfResourceDelta(
    const SelfResourceSnapshot& start,
    const SelfResourceSnapshot& end,
    double wallDurationMs) {
    SelfResourceDelta delta;
    delta.userCpuMs = std::max(0.0, end.userCpuMs - start.userCpuMs);
    delta.systemCpuMs = std::max(0.0, end.systemCpuMs - start.systemCpuMs);
    delta.totalCpuMs = delta.userCpuMs + delta.systemCpuMs;
    if (wallDurationMs > 0.0 && std::isfinite(wallDurationMs)) {
        delta.cpuPercentOfWall = (delta.totalCpuMs / wallDurationMs) * 100.0;
    }
    delta.rssMb = end.rssMb;
    delta.peakRssMb = end.peakRssMb;
    return delta;
}
