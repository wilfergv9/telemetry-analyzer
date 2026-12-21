#include "core/ProcessLauncher.hpp"

#include <cerrno>
#include <charconv>
#include <csignal>
#include <cstdio>
#include <cstring>
#include <fcntl.h>
#include <limits>
#include <sstream>
#include <sys/wait.h>
#include <thread>
#include <unistd.h>

namespace {

bool setCloexec(int fd) {
    const int flags = ::fcntl(fd, F_GETFD);
    if (flags == -1) {
        return false;
    }
    return ::fcntl(fd, F_SETFD, flags | FD_CLOEXEC) != -1;
}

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

bool writeAllBytes(int fd, const void* buffer, std::size_t size) {
    const auto* bytes = static_cast<const char*>(buffer);
    std::size_t written = 0;
    while (written < size) {
        const ssize_t res = ::write(fd, bytes + written, size - written);
        if (res > 0) {
            written += static_cast<std::size_t>(res);
        } else if (res == -1 && errno == EINTR) {
            continue;
        } else {
            return false;
        }
    }
    return true;
}

}  // namespace

int ChildExitStatus::wrapperExitCode() const {
    if (exitedNormally && exitCode) {
        return *exitCode;
    }
    if (termSignal) {
        return 128 + *termSignal;
    }
    return 1;
}

std::string cliUsage(std::string_view programName) {
    std::ostringstream out;
    out << "Usage:\n"
        << "  " << programName << " [--sessions-dir DIR]\n"
        << "  " << programName << " [--sessions-dir DIR] [--track-tree] <PID>\n"
        << "  " << programName << " [--sessions-dir DIR] -- <command> [args...]\n"
        << "  " << programName << " [-h | --help]\n";
    return out.str();
}

bool parseCliArgs(int argc, const char* const* argv, CliOptions& out, std::string& error) {
    out = CliOptions{};
    error.clear();

    if (argc <= 0 || argv == nullptr) {
        out.mode = RunMode::SystemOnly;
        return true;
    }

    for (int i = 1; i < argc; ++i) {
        const std::string_view arg = argv[i] ? std::string_view(argv[i]) : std::string_view{};

        if (arg == "--") {
            if (out.targetPid.has_value()) {
                error = "Cannot combine a target PID with '-- <command>'.";
                return false;
            }
            for (int j = i + 1; j < argc; ++j) {
                if (argv[j] != nullptr) {
                    out.commandArgs.emplace_back(argv[j]);
                }
            }
            if (out.commandArgs.empty() || out.commandArgs.front().empty()) {
                error = "Missing or empty command after '--'.";
                return false;
            }
            out.mode = RunMode::LaunchCommand;
            out.trackProcessTree = true;
            return true;
        }

        if (arg == "-h" || arg == "--help") {
            out.showHelp = true;
            return true;
        }

        if (arg == "--track-tree") {
            out.trackProcessTree = true;
            continue;
        }

        if (arg == "--sessions-dir") {
            if (i + 1 >= argc || argv[i + 1] == nullptr || argv[i + 1][0] == '\0') {
                error = "Option '--sessions-dir' requires a non-empty directory path.";
                return false;
            }
            out.sessionsDir = std::filesystem::path(argv[++i]);
            continue;
        }

        constexpr std::string_view kSessionsDirPrefix = "--sessions-dir=";
        if (arg.rfind(kSessionsDirPrefix, 0) == 0) {
            const std::string_view dirValue = arg.substr(kSessionsDirPrefix.size());
            if (dirValue.empty()) {
                error = "Option '--sessions-dir=' requires a non-empty directory path.";
                return false;
            }
            out.sessionsDir = std::filesystem::path(dirValue);
            continue;
        }

        if (!arg.empty() && arg.front() == '-') {
            error = "Unknown option: " + std::string(arg);
            return false;
        }

        if (out.targetPid.has_value()) {
            error = "Unexpected positional argument: " + std::string(arg);
            return false;
        }

        int parsedPid = 0;
        if (!parsePositivePid(arg, parsedPid)) {
            error = "Invalid PID: " + std::string(arg);
            return false;
        }
        out.targetPid = parsedPid;
        out.mode = RunMode::AttachPid;
    }

    return true;
}

std::string extractCommandBasename(std::string_view command) {
    const std::size_t slash = command.find_last_of("/\\");
    if (slash == std::string_view::npos) {
        return std::string(command);
    }
    return std::string(command.substr(slash + 1));
}

ChildProcess::~ChildProcess() {
    if (!active_) {
        return;
    }

    sendSignal(SIGTERM);
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(200);
    while (std::chrono::steady_clock::now() < deadline) {
        if (tryWait().has_value()) {
            return;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }

    sendSignal(SIGKILL);
    wait();
}

bool ChildProcess::spawn(const std::vector<std::string>& commandArgs,
                         std::string& error,
                         int& failureExitCode) {
    error.clear();
    failureExitCode = 1;

    if (active_) {
        error = "Child process is already active.";
        return false;
    }
    if (commandArgs.empty() || commandArgs.front().empty()) {
        error = "Command arguments must not be empty.";
        return false;
    }

    std::vector<char*> execArgv;
    execArgv.reserve(commandArgs.size() + 1);
    for (const std::string& arg : commandArgs) {
        execArgv.push_back(const_cast<char*>(arg.c_str()));
    }
    execArgv.push_back(nullptr);

    int errorPipe[2]{-1, -1};
    if (::pipe(errorPipe) != 0) {
        error = "Failed to create exec pipe: " + std::string(std::strerror(errno));
        return false;
    }
    if (!setCloexec(errorPipe[0]) || !setCloexec(errorPipe[1])) {
        const int err = errno;
        ::close(errorPipe[0]);
        ::close(errorPipe[1]);
        error = "Failed to configure exec pipe: " + std::string(std::strerror(err));
        return false;
    }

    std::fflush(nullptr);
    const pid_t childPid = ::fork();
    if (childPid < 0) {
        const int err = errno;
        ::close(errorPipe[0]);
        ::close(errorPipe[1]);
        error = "fork() failed: " + std::string(std::strerror(err));
        return false;
    }

    if (childPid == 0) {
        // Place child in its own process group so signals reach launchers and descendants together
        (void)::setpgid(0, 0);

        // Restore default handlers so the target program sees clean signal disposition
        struct sigaction defaultAction {};
        defaultAction.sa_handler = SIG_DFL;
        sigemptyset(&defaultAction.sa_mask);
        ::sigaction(SIGINT, &defaultAction, nullptr);
        ::sigaction(SIGTERM, &defaultAction, nullptr);

        ::close(errorPipe[0]);
        ::execvp(execArgv[0], execArgv.data());

        const int childErrno = errno;
        (void)writeAllBytes(errorPipe[1], &childErrno, sizeof(childErrno));
        ::close(errorPipe[1]);
        ::_exit(childErrno == ENOENT ? 127 : 126);
    }

    // Race-free POSIX idiom: also set child process group from parent
    (void)::setpgid(childPid, childPid);

    ::close(errorPipe[1]);

    int childErrno = 0;
    std::size_t bytesRead = 0;
    auto* dest = reinterpret_cast<char*>(&childErrno);
    while (bytesRead < sizeof(childErrno)) {
        const ssize_t res = ::read(errorPipe[0], dest + bytesRead, sizeof(childErrno) - bytesRead);
        if (res > 0) {
            bytesRead += static_cast<std::size_t>(res);
        } else if (res == 0) {
            break;
        } else if (errno != EINTR) {
            break;
        }
    }
    ::close(errorPipe[0]);

    if (bytesRead == sizeof(childErrno)) {
        int rawStatus = 0;
        while (::waitpid(childPid, &rawStatus, 0) == -1 && errno == EINTR) {
        }
        failureExitCode = (childErrno == ENOENT) ? 127 : 126;
        error = "Failed to execute '" + commandArgs.front() + "': " + std::strerror(childErrno);
        return false;
    }

    pid_ = childPid;
    active_ = true;
    status_.reset();
    return true;
}

pid_t ChildProcess::pid() const noexcept {
    return pid_;
}

bool ChildProcess::isActive() const noexcept {
    return active_;
}

void ChildProcess::recordWaitStatus(int rawStatus) {
    ChildExitStatus exitInfo;
    exitInfo.timestamp = std::chrono::system_clock::now();
    if (WIFEXITED(rawStatus)) {
        exitInfo.exitedNormally = true;
        exitInfo.exitCode = WEXITSTATUS(rawStatus);
    } else if (WIFSIGNALED(rawStatus)) {
        exitInfo.exitedNormally = false;
        exitInfo.termSignal = WTERMSIG(rawStatus);
    }
    status_ = exitInfo;
    active_ = false;
    pid_ = -1;
}

std::optional<ChildExitStatus> ChildProcess::tryWait() {
    if (!active_) {
        return status_;
    }

    int rawStatus = 0;
    pid_t res = -1;
    do {
        res = ::waitpid(pid_, &rawStatus, WNOHANG);
    } while (res == -1 && errno == EINTR);

    if (res == 0) {
        return std::nullopt;
    }
    if (res == pid_) {
        recordWaitStatus(rawStatus);
        return status_;
    }

    active_ = false;
    pid_ = -1;
    return status_;
}

std::optional<ChildExitStatus> ChildProcess::wait() {
    if (!active_) {
        return status_;
    }

    int rawStatus = 0;
    pid_t res = -1;
    do {
        res = ::waitpid(pid_, &rawStatus, 0);
    } while (res == -1 && errno == EINTR);

    if (res == pid_) {
        recordWaitStatus(rawStatus);
    } else {
        active_ = false;
        pid_ = -1;
    }
    return status_;
}

bool ChildProcess::sendSignal(int sig) const noexcept {
    if (!active_ || pid_ <= 0) {
        return false;
    }
    if (::kill(-pid_, sig) == 0) {
        return true;
    }
    if (errno == ESRCH) {
        return ::kill(pid_, sig) == 0;
    }
    return false;
}

void reapReparentedChildren(pid_t excludePid) {
    while (true) {
        siginfo_t info{};
        info.si_pid = 0;
        const int res = ::waitid(P_ALL, 0, &info, WEXITED | WNOHANG | WNOWAIT);
        if (res != 0) {
            if (errno == EINTR) {
                continue;
            }
            break;
        }
        if (info.si_pid <= 0 || info.si_pid == excludePid) {
            break;
        }
        int rawStatus = 0;
        pid_t reaped = -1;
        do {
            reaped = ::waitpid(info.si_pid, &rawStatus, WNOHANG);
        } while (reaped == -1 && errno == EINTR);
        if (reaped <= 0) {
            break;
        }
    }
}

std::optional<ChildExitStatus> ChildProcess::exitStatus() const {
    return status_;
}
