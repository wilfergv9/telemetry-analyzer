#pragma once

#include <chrono>
#include <filesystem>
#include <optional>
#include <string>
#include <string_view>
#include <sys/types.h>
#include <vector>

enum class RunMode {
    SystemOnly,
    AttachPid,
    LaunchCommand,
};

struct CliOptions {
    RunMode mode{RunMode::SystemOnly};
    bool showHelp{false};
    bool trackProcessTree{false};
    std::filesystem::path sessionsDir{"sessions"};
    std::optional<int> targetPid;
    std::vector<std::string> commandArgs;
};

struct ChildExitStatus {
    bool exitedNormally{false};
    std::optional<int> exitCode;
    std::optional<int> termSignal;
    std::chrono::system_clock::time_point timestamp{};

    int wrapperExitCode() const;
};

// Parses CLI flags, optional PID, and `-- <command> [args...]` wrapper invocation
bool parseCliArgs(int argc, const char* const* argv, CliOptions& out, std::string& error);
std::string cliUsage(std::string_view programName);

// Extracts the executable basename from a POSIX or Windows-style command path
std::string extractCommandBasename(std::string_view command);

// Reaps exited reparented grandchildren while never consuming excludePid's wait status
void reapReparentedChildren(pid_t excludePid);

class ChildProcess {
public:
    ChildProcess() = default;
    ~ChildProcess();

    ChildProcess(const ChildProcess&) = delete;
    ChildProcess& operator=(const ChildProcess&) = delete;

    // Forks and executes commandArgs via execvp, returning false if launch fails
    bool spawn(const std::vector<std::string>& commandArgs,
               std::string& error,
               int& failureExitCode);

    pid_t pid() const noexcept;
    bool isActive() const noexcept;

    std::optional<ChildExitStatus> tryWait();
    std::optional<ChildExitStatus> wait();
    bool sendSignal(int sig) const noexcept;
    std::optional<ChildExitStatus> exitStatus() const;

private:
    void recordWaitStatus(int rawStatus);

    pid_t pid_{-1};
    bool active_{false};
    std::optional<ChildExitStatus> status_;
};
