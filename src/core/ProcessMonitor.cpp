#include "core/ProcessMonitor.hpp"

#include <fstream>
#include <sstream>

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
