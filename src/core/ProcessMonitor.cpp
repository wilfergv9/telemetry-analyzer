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

    std::string line;
    while (std::getline(file, line)) {
        std::istringstream ss(line);
        std::string key;
        ss >> key;

        if (key == "Name:") {
            ss >> std::ws;                  // skip spaces after the key
            std::getline(ss, metrics.name); // the name may contain spaces
        } else if (key == "State:") {
            ss >> metrics.state;
        } else if (key == "Threads:") {
            ss >> metrics.threads;
        } else if (key == "VmRSS:") {
            uint64_t value = 0;
            if (ss >> value) {
                metrics.rssKb = value;
            }
        }
    }

    return metrics;
}
