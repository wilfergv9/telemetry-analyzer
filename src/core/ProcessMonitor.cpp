#include "core/ProcessMonitor.hpp"

#include <algorithm>
#include <array>
#include <cctype>
#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstddef>
#include <dirent.h>
#include <fcntl.h>
#include <fstream>
#include <limits>
#include <queue>
#include <sstream>
#include <string_view>
#include <sys/resource.h>
#include <tuple>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <utility>

namespace {

struct ProcStatEntry {
    char state{'\0'};
    int ppid{0};
};

struct ProcStatTable {
    std::unordered_map<int, ProcStatEntry> entries;
    std::unordered_map<int, std::vector<int>> children;
};

bool parsePositivePid(std::string_view text, int& pidOut) {
    if (text.empty()) {
        return false;
    }
    long long parsed = 0;
    const char* begin = text.data();
    const char* end = text.data() + text.size();
    const auto [ptr, ec] = std::from_chars(begin, end, parsed);
    if (ec != std::errc{} || ptr != end) {
        return false;
    }
    if (parsed <= 0 || parsed > std::numeric_limits<int>::max()) {
        return false;
    }
    pidOut = static_cast<int>(parsed);
    return true;
}

bool parseNonNegativeInt(std::string_view text, int& valueOut) {
    if (text.empty()) {
        return false;
    }
    long long parsed = 0;
    const char* begin = text.data();
    const char* end = text.data() + text.size();
    const auto [ptr, ec] = std::from_chars(begin, end, parsed);
    if (ec != std::errc{} || ptr != end) {
        return false;
    }
    if (parsed < 0 || parsed > std::numeric_limits<int>::max()) {
        return false;
    }
    valueOut = static_cast<int>(parsed);
    return true;
}

bool readProcStatFile(const std::filesystem::path& statPath, ProcStatEntry& entryOut) {
    const int fd = ::open(statPath.c_str(), O_RDONLY | O_CLOEXEC);
    if (fd < 0) {
        return false;
    }

    std::array<char, 512> buffer{};
    const ssize_t bytesRead = ::read(fd, buffer.data(), buffer.size());
    ::close(fd);
    if (bytesRead <= 0) {
        return false;
    }

    const std::string_view raw(buffer.data(), static_cast<std::size_t>(bytesRead));
    // Parse strictly after the last ')' so process names containing spaces/parentheses never break parsing
    const std::size_t rparen = raw.rfind(')');
    if (rparen == std::string_view::npos || rparen + 2 >= raw.size()) {
        return false;
    }

    std::size_t pos = rparen + 1;
    while (pos < raw.size() && std::isspace(static_cast<unsigned char>(raw[pos]))) {
        ++pos;
    }
    if (pos >= raw.size()) {
        return false;
    }
    const char state = raw[pos++];

    while (pos < raw.size() && std::isspace(static_cast<unsigned char>(raw[pos]))) {
        ++pos;
    }
    const std::size_t ppidStart = pos;
    while (pos < raw.size() && !std::isspace(static_cast<unsigned char>(raw[pos]))) {
        ++pos;
    }
    int ppid = 0;
    if (!parseNonNegativeInt(raw.substr(ppidStart, pos - ppidStart), ppid)) {
        return false;
    }

    entryOut.state = state;
    entryOut.ppid = ppid;
    return true;
}

ProcStatTable scanProcStatTable(const std::filesystem::path& procRoot) {
    ProcStatTable table;
    DIR* dir = ::opendir(procRoot.c_str());
    if (!dir) {
        return table;
    }

    while (struct dirent* ent = ::readdir(dir)) {
        int pid = 0;
        if (!parsePositivePid(ent->d_name, pid)) {
            continue;
        }
        ProcStatEntry statEntry;
        if (!readProcStatFile(procRoot / ent->d_name / "stat", statEntry)) {
            continue;
        }
        table.entries.emplace(pid, statEntry);
        if (statEntry.ppid > 0) {
            table.children[statEntry.ppid].push_back(pid);
        }
    }

    ::closedir(dir);
    return table;
}

std::vector<int> collectTreePids(const std::filesystem::path& procRoot,
                                 int rootPid,
                                 int subreaperPid) {
    if (rootPid <= 0 && subreaperPid <= 0) {
        return {};
    }

    const ProcStatTable table = scanProcStatTable(procRoot);
    std::queue<int> frontier;
    std::unordered_set<int> visited;

    if (rootPid > 0 && table.entries.find(rootPid) != table.entries.end()) {
        visited.insert(rootPid);
        frontier.push(rootPid);
    }

    if (subreaperPid > 0) {
        const auto childIt = table.children.find(subreaperPid);
        if (childIt != table.children.end()) {
            for (int childPid : childIt->second) {
                if (visited.insert(childPid).second) {
                    frontier.push(childPid);
                }
            }
        }
    }

    std::vector<int> livePids;
    while (!frontier.empty()) {
        const int currentPid = frontier.front();
        frontier.pop();

        const auto entryIt = table.entries.find(currentPid);
        if (entryIt != table.entries.end()) {
            const char state = entryIt->second.state;
            if (state != 'Z' && state != 'X') {
                livePids.push_back(currentPid);
            }
        }

        const auto childIt = table.children.find(currentPid);
        if (childIt != table.children.end()) {
            for (int childPid : childIt->second) {
                if (visited.insert(childPid).second) {
                    frontier.push(childPid);
                }
            }
        }
    }

    std::sort(livePids.begin(), livePids.end());
    return livePids;
}

bool containsCaseInsensitive(std::string_view haystack, std::string_view needle) {
    if (needle.empty() || haystack.size() < needle.size()) {
        return false;
    }

    const auto it = std::search(
        haystack.begin(), haystack.end(),
        needle.begin(), needle.end(),
        [](unsigned char a, unsigned char b) {
            return std::tolower(a) == std::tolower(b);
        });
    return it != haystack.end();
}

std::string toLowerAscii(std::string_view text) {
    std::string lower;
    lower.reserve(text.size());
    for (unsigned char ch : text) {
        lower.push_back(static_cast<char>(std::tolower(ch)));
    }
    return lower;
}

}  // namespace

ProcessMonitor::ProcessMonitor(std::filesystem::path procRoot)
    : procRoot_(std::move(procRoot)) {}

std::optional<ProcessMetrics> ProcessMonitor::getMetrics(int pid) {
    if (pid <= 0) {
        return std::nullopt;
    }
    std::ifstream file(procRoot_ / std::to_string(pid) / "status");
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

    std::ifstream file(procRoot_ / std::to_string(pid) / "cmdline", std::ios::binary);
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

    std::ifstream file(procRoot_ / std::to_string(pid) / "environ", std::ios::binary);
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
        const std::size_t entryEnd = (nulPos == std::string_view::npos) ? raw.size() : nulPos;
        const std::string_view entry(raw.data() + entryStart, entryEnd - entryStart);

        const std::size_t eqPos = entry.find('=');
        if (eqPos != std::string_view::npos && entry.substr(0, eqPos) == key) {
            return std::string(entry.substr(eqPos + 1));
        }

        if (nulPos == std::string_view::npos) {
            break;
        }
        entryStart = nulPos + 1;
    }

    return std::nullopt;
}

bool ProcessMonitor::isWrapperProcessName(std::string_view name) {
    static constexpr std::array<std::string_view, 35> kWrapperNames = {
        "sh",
        "bash",
        "dash",
        "zsh",
        "ksh",
        "fish",
        "env",
        "timeout",
        "reaper",
        "steam-launch",
        "steam-launch-wrapper",
        "pressure-vessel",
        "pv-bwrap",
        "bwrap",
        "srt-bwrap",
        "waitforexitandrun",
        "proton",
        "python",
        "python3",
        "mangohud",
        "gamemoderun",
        "wineserver",
        "wine",
        "wine64",
        "wine-preloader",
        "wine64-preloader",
        "services.exe",
        "winedevice.exe",
        "plugplay.exe",
        "svchost.exe",
        "rpcss.exe",
        "explorer.exe",
        "conhost.exe",
        "tabtip.exe",
        "start.exe",
    };

    const std::size_t sepPos = name.find_last_of("/\\");
    const std::string_view base =
        (sepPos == std::string_view::npos) ? name : name.substr(sepPos + 1);
    const std::string lower = toLowerAscii(base);
    return std::find(kWrapperNames.begin(), kWrapperNames.end(), lower) != kWrapperNames.end();
}

std::optional<std::string> ProcessMonitor::extractProtonCompatTool(std::string_view toolPaths) {
    std::size_t pos = 0;
    while (pos < toolPaths.size()) {
        const std::size_t colon = toolPaths.find(':', pos);
        const std::size_t end = (colon == std::string_view::npos) ? toolPaths.size() : colon;
        std::string_view entry = toolPaths.substr(pos, end - pos);

        while (!entry.empty() && entry.back() == '/') {
            entry.remove_suffix(1);
        }

        const std::size_t slash = entry.rfind('/');
        const std::string_view dirName =
            (slash == std::string_view::npos) ? entry : entry.substr(slash + 1);
        if (!dirName.empty() && containsCaseInsensitive(dirName, "proton")) {
            return std::string(dirName);
        }

        if (colon == std::string_view::npos) {
            break;
        }
        pos = colon + 1;
    }

    return std::nullopt;
}

std::vector<int> ProcessMonitor::listLiveTreePids(int rootPid, int subreaperPid) const {
    return collectTreePids(procRoot_, rootPid, subreaperPid);
}

std::optional<ProcessTreeMetrics> ProcessMonitor::getTreeMetrics(int rootPid, int subreaperPid) {
    const std::vector<int> livePids = collectTreePids(procRoot_, rootPid, subreaperPid);
    if (livePids.empty()) {
        return std::nullopt;
    }

    ProcessTreeMetrics result;
    bool hasAnyRss = false;
    uint64_t rssSumKb = 0;

    bool hasPrimary = false;
    std::tuple<bool, uint64_t, uint32_t, int> bestScore{false, 0, 0, 0};

    for (int pid : livePids) {
        auto metrics = getMetrics(pid);
        if (!metrics || metrics->state == "Z" || metrics->state == "X") {
            continue;
        }

        result.livePids.push_back(pid);
        result.processCount += 1;
        result.totalThreads += metrics->threads;
        if (metrics->rssKb) {
            hasAnyRss = true;
            rssSumKb += *metrics->rssKb;
        }

        std::string resolvedName = getExecutableName(pid).value_or(metrics->name);
        if (resolvedName.empty()) {
            resolvedName = metrics->name;
        }
        const bool nonWrapper = !isWrapperProcessName(resolvedName);
        const uint64_t rssVal = metrics->rssKb.value_or(0);
        const auto score = std::make_tuple(nonWrapper, rssVal, metrics->threads, pid);
        if (!hasPrimary || score > bestScore) {
            hasPrimary = true;
            bestScore = score;
            result.primaryPid = pid;
            result.primaryName = std::move(resolvedName);
            result.primaryRssKb = metrics->rssKb;
        }
    }

    if (result.processCount == 0) {
        return std::nullopt;
    }
    if (hasAnyRss) {
        result.totalRssKb = rssSumKb;
    }
    return result;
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
