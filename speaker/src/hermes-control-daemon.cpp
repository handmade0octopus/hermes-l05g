// Hermes L05G local control daemon and CLI client (C++17).
//
// Server mode: hermes-control-armhf --daemon [--no-input]
//   Owns physical buttons (evdev event0/event2), mic mute state and PCM stream
//   lifecycle, TAS5805 amplifier volume (I2C), IS31FL3236 four-digit display
//   (I2C + stock time_show AF_UNIX IPC), and a local AF_UNIX command socket.
// Client mode: hermes-control-armhf [ARGS...]
//   Connects to the AF_UNIX socket, sends one space-joined command line and
//   prints the single-line reply. Exit code 0 on "OK", 2 on "ERR", 1 on I/O error.
//
// Pure parsing/glyph helpers are compiled outside HERMES_CONTROL_LIB_ONLY so
// native unit tests can verify protocol handling without I2C/evdev hardware.

#include <algorithm>
#include <array>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <dirent.h>
#include <fcntl.h>
#include <fstream>
#include <iostream>
#include <linux/i2c.h>
#include <linux/i2c-dev.h>
#include <linux/input.h>
#include <poll.h>
#include <sstream>
#include <string>
#include <sys/ioctl.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>

namespace {

std::string join(const std::vector<std::string> &parts, size_t first) {
    std::string result;
    for (size_t index = first; index < parts.size(); ++index) {
        if (!result.empty()) result += " ";
        result += parts[index];
    }
    return result;
}

int glyph(char character) {
    switch (character) {
        case ' ': return 0x00; case '-': return 0x40; case '_': return 0x08;
        case '0': return 0x3f; case '1': return 0x06; case '2': return 0x5b;
        case '3': return 0x4f; case '4': return 0x66; case '5': case 'S': return 0x6d;
        case '6': return 0x7d; case '7': return 0x07; case '8': return 0x7f; case '9': return 0x6f;
        case 'A': case 'a': return 0x77; case 'B': case 'b': return 0x7c;
        case 'C': return 0x39; case 'c': return 0x58; case 'D': case 'd': return 0x5e;
        case 'E': case 'e': return 0x79; case 'F': case 'f': return 0x71;
        case 'G': case 'g': return 0x6f; case 'H': return 0x76; case 'h': return 0x74;
        case 'I': case 'i': return 0x06; case 'J': case 'j': return 0x1e;
        case 'L': case 'l': return 0x38; case 'N': case 'n': return 0x54;
        case 'O': return 0x3f; case 'o': return 0x5c; case 'P': case 'p': return 0x73;
        case 'r': return 0x50; case 'T': case 't': return 0x78;
        case 'U': return 0x3e; case 'u': return 0x1c; case 'Y': case 'y': return 0x6e;
        default: return -1;
    }
}

bool parseVolume(const std::string &text, int &out) {
    if (text.empty()) return false;
    for (char c : text) if (c < '0' || c > '9') return false;
    long value = std::strtol(text.c_str(), nullptr, 10);
    if (value < 0 || value > 100) return false;
    out = static_cast<int>(value);
    return true;
}

bool parseInt64Strict(const std::string &text, int64_t &out) {
    if (text.empty()) return false;
    size_t start = (text[0] == '-') ? 1 : 0;
    if (start >= text.size()) return false;
    for (size_t i = start; i < text.size(); ++i) {
        if (text[i] < '0' || text[i] > '9') return false;
    }
    errno = 0;
    char *end = nullptr;
    long long value = std::strtoll(text.c_str(), &end, 10);
    if (errno == ERANGE || !end || *end != '\0') return false;
    out = static_cast<int64_t>(value);
    return true;
}

bool parseSeconds(const std::string &text, int &out) {
    int64_t value = 0;
    if (!parseInt64Strict(text, value) || value < 1 || value > 60) return false;
    out = static_cast<int>(value);
    return true;
}

bool parseUInt64Strict(const std::string &text, uint64_t &out) {
    if (text.empty()) return false;
    for (char c : text) if (c < '0' || c > '9') return false;
    errno = 0;
    char *end = nullptr;
    unsigned long long value = std::strtoull(text.c_str(), &end, 10);
    if (errno == ERANGE || !end || *end != '\0') return false;
    out = static_cast<uint64_t>(value);
    return true;
}

int snapStep10(int value) {
    return std::max(0, std::min(100, ((value + 5) / 10) * 10));
}

bool masksForText(const std::string &text, std::array<uint8_t, 4> &masks) {
    if (text.empty() || text.size() > 4) return false;
    std::array<uint8_t, 4> result{};
    std::string padded(4 - text.size(), ' ');
    padded += text;
    for (size_t index = 0; index < 4; ++index) {
        int value = glyph(padded[index]);
        if (value < 0) return false;
        result[index] = static_cast<uint8_t>(value);
    }
    masks = result;
    return true;
}

// Pure representation of a validated local-socket request.
struct ControlRequest {
    enum class Kind {
        EmptyError, UnknownError,
        Ping, Status,
        MuteGet, MuteToggle, MuteSet,
        VolumeGet, VolumeUp, VolumeDown, VolumeRestore, VolumeCandidate, VolumeSet,
        MusicStart, MusicStop, MusicSet, MusicUp, MusicDown, MusicStatus,
        VoiceStart, VoiceEnd, VoiceStatus,
        DisplayStatus, DisplayClock, DisplayNumeric, DisplayVolume, DisplayText, DisplayRaw
    } kind = Kind::UnknownError;
    std::string error;
    bool mute_value = false;
    bool has_value = false;       // MUSIC START optional volume argument present
    bool has_voice_gen = false;   // VOICE END optional generation argument present
    std::string text;
    int number = 0;       // volume value, timeout seconds, etc.
    int64_t parameter = 0;
    uint64_t voice_gen = 0;
    std::array<uint8_t, 4> masks{{0, 0, 0, 0}};
    enum class Numeric { Armed, Busy, Play } numeric = Numeric::Armed;
};

ControlRequest parseControlRequest(const std::string &line) {
    std::istringstream input(line);
    std::vector<std::string> parts;
    std::string part;
    while (input >> part) parts.push_back(part);

    ControlRequest req;
    auto fail = [](ControlRequest::Kind kind, const std::string &err) {
        ControlRequest r;
        r.kind = kind;
        r.error = err;
        return r;
    };

    if (parts.empty()) return fail(ControlRequest::Kind::EmptyError, "ERR empty");
    const std::string &cmd = parts[0];
    if (cmd == "PING") {
        req.kind = ControlRequest::Kind::Ping;
        return req;
    }
    if (cmd == "STATUS") {
        req.kind = ControlRequest::Kind::Status;
        return req;
    }
    if (cmd == "MUTE") {
        if (parts.size() == 1 || parts[1] == "GET") {
            req.kind = ControlRequest::Kind::MuteGet;
            return req;
        }
        if (parts[1] == "TOGGLE") {
            req.kind = ControlRequest::Kind::MuteToggle;
            return req;
        }
        if (parts[1] == "SET" && parts.size() >= 3) {
            const std::string &value = parts[2];
            if (value == "1" || value == "ON" || value == "on") {
                req.kind = ControlRequest::Kind::MuteSet;
                req.mute_value = true;
                return req;
            }
            if (value == "0" || value == "OFF" || value == "off") {
                req.kind = ControlRequest::Kind::MuteSet;
                req.mute_value = false;
                return req;
            }
            return fail(ControlRequest::Kind::UnknownError, "ERR mute value");
        }
        return fail(ControlRequest::Kind::UnknownError, "ERR mute syntax");
    }
    if (cmd == "VOLUME") {
        if (parts.size() == 1 || parts[1] == "GET") {
            req.kind = ControlRequest::Kind::VolumeGet;
            return req;
        }
        if (parts[1] == "UP") { req.kind = ControlRequest::Kind::VolumeUp; return req; }
        if (parts[1] == "DOWN") { req.kind = ControlRequest::Kind::VolumeDown; return req; }
        if (parts[1] == "RESTORE") { req.kind = ControlRequest::Kind::VolumeRestore; return req; }
        if ((parts[1] == "CANDIDATE" || parts[1] == "AUTO") && parts.size() >= 3) {
            int target = 0;
            if (!parseVolume(parts[2], target)) {
                return fail(ControlRequest::Kind::UnknownError, "ERR volume target");
            }
            req.kind = ControlRequest::Kind::VolumeCandidate;
            req.number = snapStep10(target);
            return req;
        }
        if (parts[1] == "SET" && parts.size() >= 3) {
            if (parts[2] == "AUTO") {
                req.kind = ControlRequest::Kind::VolumeSet;
                req.text = "AUTO";
                return req;
            }
            int value = 0;
            if (!parseVolume(parts[2], value)) {
                return fail(ControlRequest::Kind::UnknownError, "ERR volume value");
            }
            req.kind = ControlRequest::Kind::VolumeSet;
            req.number = snapStep10(value);
            req.text = std::to_string(req.number);
            return req;
        }
        return fail(ControlRequest::Kind::UnknownError, "ERR volume syntax");
    }
    if (cmd == "MUSIC") {
        if (parts.size() == 1 || parts[1] == "GET" || parts[1] == "STATUS") {
            req.kind = ControlRequest::Kind::MusicStatus;
            return req;
        }
        if (parts[1] == "START") {
            req.kind = ControlRequest::Kind::MusicStart;
            if (parts.size() >= 3) {
                int value = 0;
                if (!parseVolume(parts[2], value)) {
                    return fail(ControlRequest::Kind::UnknownError, "ERR music volume value");
                }
                req.has_value = true;
                req.number = value;  // exact 0..100 (music level is not snapped to 10)
            }
            return req;
        }
        if (parts[1] == "STOP" || parts[1] == "OFF") {
            req.kind = ControlRequest::Kind::MusicStop;
            return req;
        }
        if (parts[1] == "SET" && parts.size() >= 3) {
            int value = 0;
            if (!parseVolume(parts[2], value)) {
                return fail(ControlRequest::Kind::UnknownError, "ERR music volume value");
            }
            req.kind = ControlRequest::Kind::MusicSet;
            req.number = value;
            return req;
        }
        if (parts[1] == "UP") { req.kind = ControlRequest::Kind::MusicUp; return req; }
        if (parts[1] == "DOWN") { req.kind = ControlRequest::Kind::MusicDown; return req; }
        return fail(ControlRequest::Kind::UnknownError, "ERR music syntax");
    }
    if (cmd == "VOICE") {
        if (parts.size() == 1 || parts[1] == "GET" || parts[1] == "STATUS") {
            req.kind = ControlRequest::Kind::VoiceStatus;
            return req;
        }
        if (parts[1] == "START" || parts[1] == "BEGIN") {
            req.kind = ControlRequest::Kind::VoiceStart;
            return req;
        }
        if (parts[1] == "END" || parts[1] == "STOP") {
            req.kind = ControlRequest::Kind::VoiceEnd;
            if (parts.size() >= 3) {
                uint64_t gen = 0;
                if (!parseUInt64Strict(parts[2], gen)) {
                    return fail(ControlRequest::Kind::UnknownError, "ERR voice gen");
                }
                req.has_voice_gen = true;
                req.voice_gen = gen;
            }
            return req;
        }
        return fail(ControlRequest::Kind::UnknownError, "ERR voice syntax");
    }
    if (cmd == "DISPLAY") {
        if (parts.size() < 2 || parts[1] == "STATUS") {
            req.kind = ControlRequest::Kind::DisplayStatus;
            return req;
        }
        if (parts[1] == "CLOCK") { req.kind = ControlRequest::Kind::DisplayClock; return req; }
        if (parts[1] == "ARMED" || parts[1] == "BUSY" || parts[1] == "PLAY") {
            int64_t value = 0;
            if (parts.size() >= 3 && parseInt64Strict(parts[2], value)) {
                req.kind = ControlRequest::Kind::DisplayNumeric;
                req.numeric = parts[1] == "ARMED" ? ControlRequest::Numeric::Armed
                            : parts[1] == "BUSY" ? ControlRequest::Numeric::Busy
                                                 : ControlRequest::Numeric::Play;
                req.parameter = value;
                return req;
            }
            return fail(ControlRequest::Kind::UnknownError, "ERR display syntax");
        }
        if (parts[1] == "VOLUME" && parts.size() == 4) {
            int seconds = 0;
            if (!parseSeconds(parts[2], seconds)) {
                return fail(ControlRequest::Kind::UnknownError, "ERR volume display");
            }
            const std::string &text = parts[3];
            if (text.empty() || text.size() > 4) {
                return fail(ControlRequest::Kind::UnknownError, "ERR volume display");
            }
            for (char character : text) {
                if (glyph(character) < 0) return fail(ControlRequest::Kind::UnknownError, "ERR unsupported glyph");
            }
            req.kind = ControlRequest::Kind::DisplayVolume;
            req.number = seconds;
            req.text = text;
            return req;
        }
        if (parts[1] == "TEXT" && parts.size() >= 4) {
            int seconds = 0;
            std::string text = join(parts, 3);
            if (!parseSeconds(parts[2], seconds) || text.empty() || text.size() > 64) {
                return fail(ControlRequest::Kind::UnknownError, "ERR text arguments");
            }
            for (char character : text) {
                if (glyph(character) < 0) return fail(ControlRequest::Kind::UnknownError, "ERR unsupported glyph");
            }
            req.kind = ControlRequest::Kind::DisplayText;
            req.number = seconds;
            req.text = text;
            return req;
        }
        if (parts[1] == "RAW" && parts.size() == 7) {
            int seconds = 0;
            if (!parseSeconds(parts[2], seconds)) {
                return fail(ControlRequest::Kind::UnknownError, "ERR raw timeout");
            }
            std::array<uint8_t, 4> masks{};
            for (int index = 0; index < 4; ++index) {
                const std::string &token = parts[index + 3];
                char *end = nullptr;
                unsigned long raw = std::strtoul(token.c_str(), &end, 0);
                if (!end || end == token.c_str() || *end != '\0') {
                    return fail(ControlRequest::Kind::UnknownError, "ERR display syntax");
                }
                masks[index] = static_cast<uint8_t>(raw & 0x7fUL);
            }
            req.kind = ControlRequest::Kind::DisplayRaw;
            req.number = seconds;
            req.masks = masks;
            return req;
        }
        return fail(ControlRequest::Kind::UnknownError, "ERR display syntax");
    }
    return fail(ControlRequest::Kind::UnknownError, "ERR unknown command");
}

#ifndef HERMES_CONTROL_LIB_ONLY

int64_t epochSeconds() { return ::time(nullptr); }

std::string envOr(const char *name, const char *fallback) {
    const char *value = std::getenv(name);
    return (value && value[0]) ? std::string(value) : std::string(fallback);
}

std::string baseDir() { return envOr("HERMES_BASE_DIR", "/data/hermes"); }
std::string tmpDir() { return envOr("HERMES_TMP_DIR", "/tmp"); }
std::string socketPath() {
    const char *explicit_path = std::getenv("HERMES_CONTROL_SOCKET");
    if (explicit_path && explicit_path[0]) return std::string(explicit_path);
    return tmpDir() + "/hermes-control.sock";
}

std::string readText(const std::string &path) {
    std::ifstream input(path);
    std::ostringstream data;
    data << input.rdbuf();
    std::string value = data.str();
    while (!value.empty() && (value.back() == '\n' || value.back() == '\r' || value.back() == ' ')) value.pop_back();
    return value;
}

bool writeText(const std::string &path, const std::string &value, mode_t mode = 0600) {
    std::string temporary = path + ".tmp." + std::to_string(::getpid());
    int fd = ::open(temporary.c_str(), O_WRONLY | O_CREAT | O_TRUNC, mode);
    if (fd < 0) return false;
    std::string data = value + "\n";
    ssize_t done = ::write(fd, data.data(), data.size());
    ::close(fd);
    if (done != static_cast<ssize_t>(data.size())) { ::unlink(temporary.c_str()); return false; }
    if (::rename(temporary.c_str(), path.c_str()) < 0) { ::unlink(temporary.c_str()); return false; }
    return true;
}

volatile sig_atomic_t running = 1;
void onSignal(int) { running = 0; }

int64_t monotonicMs() {
    return std::chrono::duration_cast<std::chrono::milliseconds>(
        std::chrono::steady_clock::now().time_since_epoch()).count();
}

bool writeSysfs(const std::string &path, int value) {
    int fd = ::open(path.c_str(), O_WRONLY);
    if (fd < 0) return false;
    std::string data = std::to_string(value);
    bool ok = ::write(fd, data.data(), data.size()) == static_cast<ssize_t>(data.size());
    ::close(fd);
    return ok;
}

int runCommand(const std::vector<std::string> &arguments, const std::string &output = "/dev/null") {
    if (arguments.empty()) return -1;
    pid_t child = ::fork();
    if (child == 0) {
        int nullfd = ::open("/dev/null", O_RDONLY);
        if (nullfd >= 0) ::dup2(nullfd, STDIN_FILENO);
        int outfd = ::open(output.c_str(), O_WRONLY | O_CREAT | O_APPEND, 0600);
        if (outfd >= 0) { ::dup2(outfd, STDOUT_FILENO); ::dup2(outfd, STDERR_FILENO); }
        std::vector<char *> argv;
        for (const auto &part : arguments) argv.push_back(const_cast<char *>(part.c_str()));
        argv.push_back(nullptr);
        ::execv(argv[0], argv.data());
        _exit(127);
    }
    if (child < 0) return -1;
    int status = 0;
    while (::waitpid(child, &status, 0) < 0 && errno == EINTR) {}
    return WIFEXITED(status) ? WEXITSTATUS(status) : -1;
}

pid_t spawnDetached(const std::string &path, const std::string &log) {
    pid_t child = ::fork();
    if (child != 0) return child;
    int nullfd = ::open("/dev/null", O_RDONLY);
    if (nullfd >= 0) ::dup2(nullfd, STDIN_FILENO);
    int outfd = ::open(log.c_str(), O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (outfd >= 0) { ::dup2(outfd, STDOUT_FILENO); ::dup2(outfd, STDERR_FILENO); }
    ::setsid();
    ::execl(path.c_str(), path.c_str(), static_cast<char *>(nullptr));
    _exit(127);
}

bool pidMatches(pid_t pid, const std::string &needle) {
    if (pid <= 0 || ::kill(pid, 0) < 0) return false;
    std::string path = "/proc/" + std::to_string(pid) + "/cmdline";
    std::string command = readText(path);
    return command.find(needle) != std::string::npos;
}

int i2cWrite(int fd, uint8_t reg, uint8_t value) {
    union i2c_smbus_data data{};
    struct i2c_smbus_ioctl_data args{};
    data.byte = value;
    args.read_write = I2C_SMBUS_WRITE;
    args.command = reg;
    args.size = I2C_SMBUS_BYTE_DATA;
    args.data = &data;
    return ::ioctl(fd, I2C_SMBUS, &args);
}

class Daemon {
public:
    // testMode skips all hardware I/O (I2C, sysfs LEDs, input events, external
    // helper processes) and records TAS5805 register writes in debug fields so
    // the exact arbitration logic can be unit-tested natively off-speaker.
    explicit Daemon(bool inputs, bool testMode = false) : enableInputs(inputs), testMode(testMode) {
        // /tmp is tmpfs on the speaker (volatile across reboots): restoring from the
        // marker survives daemon restarts only within the same boot.
        musicActive = (::access(musicActivePath().c_str(), F_OK) == 0);
    }
    ~Daemon() {
        if (socketFd >= 0) {
            ::close(socketFd);
            ::unlink(socketPath().c_str());
        }
        if (event0 >= 0) ::close(event0);
        if (event2 >= 0) ::close(event2);
        if (i2cFd >= 0) ::close(i2cFd);
        if (tasFd >= 0) ::close(tasFd);
    }

    int debugLastDacValue() const { return lastDacLevel; }
    int debugLastTasValue() const { return debugTasValue; }
    int debugTasWrites() const { return debugDacWrites; }
    std::string handleLine(const std::string &line) { return request(line); }

    bool initialize() {
        if (!setupSocket()) return false;
        musicActive = (::access(musicActivePath().c_str(), F_OK) == 0);
        if (testMode) {
            restoreVolume();
            writeDisplayState("CLOCK 0");
            std::cerr << "Hermes control daemon ready (testMode); inputs=0\n";
            return true;
        }
        std::string dispI2c = envOr("HERMES_DISPLAY_I2C_DEV", "/dev/i2c-1");
        i2cFd = ::open(dispI2c.c_str(), O_RDWR);
        if (i2cFd < 0 || ::ioctl(i2cFd, I2C_SLAVE_FORCE, 0x3c) < 0) {
            std::cerr << "I2C initialization failed: " << std::strerror(errno) << "\n";
            return false;
        }
        std::string ampI2c = envOr("HERMES_AMP_I2C_DEV", "/dev/i2c-0");
        tasFd = ::open(ampI2c.c_str(), O_RDWR);
        if (tasFd < 0 || ::ioctl(tasFd, I2C_SLAVE_FORCE, 0x2c) < 0) {
            std::cerr << "TAS5805 I2C initialization failed: " << std::strerror(errno) << "\n";
            return false;
        }
        // TAS5805 digital volume register 0x4C lives in book 0, page 0.
        tas5805Write(0x00, 0x00);
        if (!initializeDisplayHardware()) return false;
        if (enableInputs) openInputs();
        restoreVolume();
        setLed();
        beginClock();
        std::cerr << "Hermes control daemon ready; inputs=" << (enableInputs ? 1 : 0) << "\n";
        return true;
    }

    void run() {
        while (running) {
            reapChildren();
            int64_t now = monotonicMs();
            processDisplay(now);
            if (enableInputs && (event0 < 0 || event2 < 0) && now >= nextInputRetry) openInputs();
            struct pollfd fds[3];
            int count = 0;
            fds[count++] = {socketFd, POLLIN, 0};
            int event0Index = -1, event2Index = -1;
            if (event0 >= 0) { event0Index = count; fds[count++] = {event0, POLLIN, 0}; }
            if (event2 >= 0) { event2Index = count; fds[count++] = {event2, POLLIN, 0}; }
            int timeout = 100;
            if (clockStep || displayMode != Mode::Clock) timeout = 25;
            int result = ::poll(fds, count, timeout);
            if (result < 0) { if (errno == EINTR) continue; break; }
            if (result == 0) continue;
            if (fds[0].revents & POLLIN) acceptClient();
            if (event0Index >= 0 && (fds[event0Index].revents & (POLLIN | POLLERR | POLLHUP))) handleInput(0);
            if (event2Index >= 0 && (fds[event2Index].revents & (POLLIN | POLLERR | POLLHUP))) handleInput(2);
        }
    }

private:
    enum class Mode { Clock, Armed, Busy, Play, Volume, Text, Raw };
    bool enableInputs;
    bool testMode = false;
    bool musicActive = false;   // music session active (even while paused for voice)
    bool voiceActive = false;   // chime / command capture / BUSY / TTS in progress
    int voiceDacLevel = -1;     // latched voice DAC level for the whole voice session
    uint64_t voiceGeneration = 0;
    int lastDacLevel = -1;
    int debugTasValue = -1;
    int debugDacWrites = 0;
    int socketFd = -1, event0 = -1, event2 = -1, i2cFd = -1, tasFd = -1;
    int64_t nextInputRetry = 0;
    Mode displayMode = Mode::Clock;
    std::string displayText;
    std::array<uint8_t, 4> rawMasks{{0, 0, 0, 0}};
    int64_t displayParameter = 0, displayExpires = 0, nextRender = 0;
    int playPhase = 0, scrollOffset = 0;
    int clockStep = 0;
    int64_t clockDue = 0;
    uint64_t displayGeneration = 0;
    bool actionVolumeHeld = false;
    int heldAutoShown = -1;

    static constexpr int channels[4][7] = {
        {24,27,28,26,22,23,25}, {33,35,34,31,29,30,32},
        {4,8,7,6,2,3,5}, {11,15,14,13,10,9,12},
    };

    void log(const std::string &message) {
        std::cerr << "[" << epochSeconds() << "] " << message << "\n";
    }

    std::string mutedPath() const { return baseDir() + "/mic-muted"; }
    std::string volumePath() const { return baseDir() + "/volume-state"; }
    std::string manualVolumePath() const { return baseDir() + "/manual-volume"; }
    std::string musicVolumePath() const { return baseDir() + "/music-volume"; }
    std::string autoTargetPath() const { return tmpDir() + "/hermes-auto-volume-target"; }
    std::string displayStatePath() const { return tmpDir() + "/hermes-display-state"; }
    std::string audioSourcePath() const { return tmpDir() + "/hermes-audio-source"; }
    std::string musicActivePath() const { return tmpDir() + "/hermes-music-active"; }
    std::string streamPidPath() const { return baseDir() + "/stream.pid"; }
    std::string controlPidPath() const { return baseDir() + "/control.pid"; }

    bool setupSocket() {
        socketFd = ::socket(AF_UNIX, SOCK_STREAM, 0);
        if (socketFd < 0) return false;
        std::string path = socketPath();
        ::unlink(path.c_str());
        sockaddr_un address{};
        address.sun_family = AF_UNIX;
        std::snprintf(address.sun_path, sizeof(address.sun_path), "%s", path.c_str());
        if (::bind(socketFd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) < 0) return false;
        ::chmod(path.c_str(), 0600);
        return ::listen(socketFd, 8) == 0;
    }

    void openInputs() {
        if (event0 < 0) {
            std::string dev0 = envOr("HERMES_INPUT_EVENT_MUTE", "/dev/input/event0");
            event0 = ::open(dev0.c_str(), O_RDONLY | O_NONBLOCK);
            if (event0 >= 0) ::fcntl(event0, F_SETFD, FD_CLOEXEC);
        }
        if (event2 < 0) {
            std::string dev2 = envOr("HERMES_INPUT_EVENT_KEYS", "/dev/input/event2");
            event2 = ::open(dev2.c_str(), O_RDONLY | O_NONBLOCK);
            if (event2 >= 0) ::fcntl(event2, F_SETFD, FD_CLOEXEC);
        }
        nextInputRetry = monotonicMs() + 5000;
        if (event0 >= 0 && event2 >= 0) log("Physical inputs opened");
    }

    void reapChildren() { while (::waitpid(-1, nullptr, WNOHANG) > 0) {} }

    bool initializeDisplayHardware() {
        if (i2cWrite(i2cFd, 0x00, 1) < 0) return false;
        for (uint8_t reg = 0x26; reg < 0x4a; ++reg) if (i2cWrite(i2cFd, reg, 1) < 0) return false;
        if (i2cWrite(i2cFd, 0x4a, 0) < 0 || i2cWrite(i2cFd, 0x4b, 1) < 0) return false;
        for (uint8_t channel = 1; channel <= 36; ++channel) if (i2cWrite(i2cFd, channel, 0) < 0) return false;
        return i2cWrite(i2cFd, 0x25, 0) == 0;
    }

    bool writeMasks(const std::array<uint8_t, 4> &masks) {
        if (testMode) return true;
        for (uint8_t channel = 1; channel <= 36; ++channel) if (i2cWrite(i2cFd, channel, 0) < 0) return false;
        for (int position = 0; position < 4; ++position) {
            for (int segment = 0; segment < 7; ++segment) {
                if (masks[position] & (1 << segment)) {
                    if (i2cWrite(i2cFd, channels[position][segment], 68) < 0) return false;
                }
            }
        }
        return i2cWrite(i2cFd, 0x25, 0) == 0;
    }

    bool showText(const std::string &text) {
        std::array<uint8_t, 4> masks;
        if (!masksForText(text, masks)) return false;
        rawMasks = masks;
        return writeMasks(masks);
    }

    std::string numberText(int value, bool pad = true) {
        value = std::max(0, std::min(9999, value));
        char buffer[8];
        std::snprintf(buffer, sizeof(buffer), pad ? "%04d" : "%d", value);
        return buffer;
    }

    void stockNet(int state) {
        if (testMode) return;
        runCommand({baseDir() + "/stock-display-net-armhf", std::to_string(state), "0"},
                   tmpDir() + "/hermes-display-ipc.log");
    }

    void writeDisplayState(const std::string &value) { writeText(displayStatePath(), value); }

    void beginClock() {
        actionVolumeHeld = false;
        ++displayGeneration;
        displayMode = Mode::Clock;
        clockStep = 2;
        clockDue = monotonicMs();
        writeDisplayState("CLOCK 0");
    }

    void prepareRaw(Mode mode) {
        if (displayMode == Mode::Clock || clockStep) stockNet(1);
        clockStep = 0;
        displayMode = mode;
        ++displayGeneration;
        nextRender = 0;
        scrollOffset = 0;
    }

    void showTransient(const std::string &text, int seconds, bool volume) {
        prepareRaw(volume ? Mode::Volume : Mode::Text);
        displayText = text;
        displayExpires = monotonicMs() + seconds * 1000;
        writeDisplayState(std::string(volume ? "VOLUME " : "TEXT ") + text + " " + std::to_string(epochSeconds() + seconds));
        if (!showText(text.size() > 4 ? "    " : text)) log("Unsupported or failed text render");
        if (text.size() > 4) nextRender = monotonicMs();
    }

    void showRaw(const std::array<uint8_t, 4> &masks, int seconds) {
        prepareRaw(Mode::Raw);
        rawMasks = masks;
        displayExpires = monotonicMs() + seconds * 1000;
        writeDisplayState("RAW " + std::to_string(epochSeconds() + seconds));
        writeMasks(rawMasks);
    }

    void setNumericMode(Mode mode, int64_t parameter) {
        actionVolumeHeld = false;
        prepareRaw(mode);
        displayParameter = parameter;
        displayExpires = 0;
        playPhase = 0;
        writeDisplayState(mode == Mode::Armed ? "ARMED" : mode == Mode::Busy ? "BUSY" : "PLAY");
        renderNumeric();
    }

    void renderNumeric() {
        if (displayMode == Mode::Armed) {
            int value = static_cast<int>(std::max<int64_t>(0, displayParameter - epochSeconds()));
            showText(numberText(value));
            writeDisplayState("ARMED " + std::to_string(displayParameter));
            nextRender = monotonicMs() + 1000;
        } else if (displayMode == Mode::Busy) {
            int value = static_cast<int>(std::max<int64_t>(0, epochSeconds() - displayParameter));
            showText(numberText(value));
            writeDisplayState("BUSY " + std::to_string(displayParameter));
            nextRender = monotonicMs() + 1000;
        } else if (displayMode == Mode::Play) {
            const int values[4] = {1, 10, 100, 1000};
            showText(numberText(values[playPhase % 4]));
            ++playPhase;
            writeDisplayState("PLAY " + std::to_string(displayParameter));
            nextRender = monotonicMs() + 500;
        }
    }

    void showHeldAutoTarget() {
        int target = snapStep10(autoTarget());
        heldAutoShown = target;
        std::string text = std::to_string(target);
        prepareRaw(Mode::Volume);
        displayExpires = monotonicMs() + 5000;
        writeDisplayState("VOLUME " + text + " " + std::to_string(epochSeconds() + 5));
        showText(text);
    }

    void processDisplay(int64_t now) {
        if (actionVolumeHeld) {
            if (displayMode == Mode::Volume) {
                displayExpires = now + 5000;  // hold past normal timeout; auto-expires if release is lost
                if (snapStep10(autoTarget()) != heldAutoShown) showHeldAutoTarget();
            } else {
                actionVolumeHeld = false;
            }
        }
        if (clockStep && now >= clockDue) {
            stockNet(clockStep);
            if (clockStep == 2) { clockStep = 3; clockDue = now + 1000; }
            else if (clockStep == 3) { clockStep = 6; clockDue = now + 1000; }
            else {
                clockStep = 0;
                if (!testMode) {
                    runCommand({baseDir() + "/stock-display-ipc-armhf", "0x2b",
                                "{\"aml_screen_bright\":{\"screen_brightness\":68}}"},
                               tmpDir() + "/hermes-display-ipc.log");
                }
            }
        }
        if ((displayMode == Mode::Volume || displayMode == Mode::Text || displayMode == Mode::Raw) &&
            displayExpires && now >= displayExpires) {
            beginClock();
            return;
        }
        if (displayMode == Mode::Armed || displayMode == Mode::Busy || displayMode == Mode::Play) {
            if (now >= nextRender) renderNumeric();
        } else if (displayMode == Mode::Text && displayText.size() > 4 && now >= nextRender) {
            std::string tape = "   " + displayText + "   ";
            int maximum = static_cast<int>(tape.size()) - 4;
            std::string window = tape.substr(std::min(scrollOffset, maximum), 4);
            showText(window);
            scrollOffset = scrollOffset >= maximum ? 0 : scrollOffset + 1;
            nextRender = now + 350;
        }
    }

    bool muted() const { return ::access(mutedPath().c_str(), F_OK) == 0; }

    void setLed() {
        if (testMode) return;
        bool orange = muted();
        writeSysfs("/sys/class/leds/red/brightness", orange ? 48 : 0);
        writeSysfs("/sys/class/leds/green/brightness", orange ? 16 : 0);
        writeSysfs("/sys/class/leds/blue/brightness", 0);
    }

    void stopStream() {
        if (testMode) return;
        // Kill the whole session/process group of the spawned stream-mic.sh first
        // so its subshells, arecord, auto-volume-local and nc all exit together.
        pid_t stream = std::strtol(readText(streamPidPath()).c_str(), nullptr, 10);
        if (pidMatches(stream, "stream-mic.sh")) {
            ::kill(-stream, SIGKILL);
            ::kill(stream, SIGKILL);
        }
        DIR *proc = ::opendir("/proc");
        if (proc) {
            const std::string self_base = baseDir();
            const std::string cap_dev = envOr("HERMES_ALSA_CAPTURE_DEVICE", "hw:0,3");
            const std::string needle_script = self_base + "/stream-mic.sh";
            const std::string needle_auto = self_base + "/auto-volume-local-armhf";
            while (dirent *entry = ::readdir(proc)) {
                char *end = nullptr;
                long pid = std::strtol(entry->d_name, &end, 10);
                if (!end || *end || pid <= 0 || static_cast<pid_t>(pid) == ::getpid()) continue;
                std::string command = readText("/proc/" + std::to_string(pid) + "/cmdline");
                std::string comm = readText("/proc/" + std::to_string(pid) + "/comm");
                bool is_hermes_stream = command.find(needle_script) != std::string::npos ||
                                        command.find(needle_auto) != std::string::npos ||
                                        (comm == "arecord" && command.find(cap_dev) != std::string::npos);
                if (is_hermes_stream) ::kill(static_cast<pid_t>(pid), SIGKILL);
            }
            ::closedir(proc);
        }
        ::unlink(streamPidPath().c_str());
    }

    void startStreamIfAllowed() {
        if (testMode) return;
        if (runCommand({baseDir() + "/night-guard.sh", "allowed"}) != 0) return;
        pid_t control = std::strtol(readText(controlPidPath()).c_str(), nullptr, 10);
        if (!pidMatches(control, "control-loop.sh")) return;
        pid_t stream = std::strtol(readText(streamPidPath()).c_str(), nullptr, 10);
        if (pidMatches(stream, "stream-mic.sh")) return;
        pid_t child = spawnDetached(baseDir() + "/stream-mic.sh", tmpDir() + "/hermes-stream.log");
        if (child > 0) writeText(streamPidPath(), std::to_string(child));
    }

    void setMute(bool value) {
        if (value == muted()) return;
        if (value) {
            writeText(mutedPath(), "1");
            setLed();
            stopStream();
        } else {
            ::unlink(mutedPath().c_str());
            setLed();
            startStreamIfAllowed();
        }
        log(std::string("mute=") + (value ? "1" : "0"));
    }

    bool tas5805Write(uint8_t reg, uint8_t value) {
        if (testMode) {
            if (reg == 0x4c) {
                debugTasValue = value;
                ++debugDacWrites;
            }
            return true;
        }
        if (tasFd < 0) return false;
        struct i2c_smbus_ioctl_data args{};
        union i2c_smbus_data data{};
        data.byte = value;
        args.read_write = I2C_SMBUS_WRITE;
        args.command = reg;
        args.size = I2C_SMBUS_BYTE_DATA;
        args.data = &data;
        return ::ioctl(tasFd, I2C_SMBUS, &args) == 0;
    }

    int autoTarget() {
        int target = 50;
        std::string value = readText(autoTargetPath());
        if (!value.empty() && !parseVolume(value, target)) return 50;
        return snapStep10(target);
    }

    int manualVolume() {
        // Last user-chosen manual level is kept separately from AUTO target and
        // is never overwritten by auto-volume updates. Always a multiple of 10.
        int value = 60;
        std::string saved = readText(manualVolumePath());
        if (!saved.empty() && parseVolume(saved, value)) return snapStep10(value);
        std::string state = readText(volumePath());
        if (parseVolume(state, value)) return snapStep10(value);
        return 60;
    }

    bool autoMode() { return readText(volumePath()) == "AUTO"; }

    void applyVolume(int value) {
        // "Master" in /etc/asound.conf is a fake OEM softvol whose slave is null;
        // hw:0,2 playback bypasses it. Real gain is TAS5805 DIG_VOL_CTL (0x4C):
        // 0x30 = 0 dB, each LSB = -0.5 dB, 0xFF = digital mute.
        value = std::max(0, std::min(100, value));
        lastDacLevel = value;
        uint8_t regValue = value == 0 ? 0xff : static_cast<uint8_t>(0x94 - value);
        if (!tas5805Write(0x4c, regValue)) {
            log("volume I2C write failed: " + std::to_string(value));
        }
    }

    void saveVolume(const std::string &state) { writeText(volumePath(), state); }
    void saveManualVolume(int value) { writeText(manualVolumePath(), std::to_string(value)); }

    int musicVolume() {
        // Music volume lives in its own persistent file and is NEVER written by
        // voice VOLUME SET/AUTO or by AUTO candidates. Default safe level is 20.
        int value = 20;
        std::string saved = readText(musicVolumePath());
        if (!saved.empty() && parseVolume(saved, value)) return value;
        return 20;
    }

    void saveMusicVolume(int value) {
        value = std::max(0, std::min(100, value));
        writeText(musicVolumePath(), std::to_string(value));
    }

    int voiceVolume() { return autoMode() ? autoTarget() : manualVolume(); }

    bool musicAudible() { return musicActive && !voiceActive; }

    std::string sourceName() const {
        if (voiceActive) return "VOICE";
        if (musicActive) return "MUSIC";
        return "IDLE";
    }

    // Single point of arbitration for the shared TAS5805 0x4C register.
    //  - VOICE (chime / listening / BUSY / TTS): voice level (manual or AUTO target
    //    latched at first VOICE START of the phase; AUTO candidates do not touch DAC).
    //  - MUSIC (music session audible, not in voice): music-volume.
    //  - IDLE (no voice, no music): voice level; AUTO candidates apply here only.
    // Never modifies manual-volume or volume-state (voice settings stay separate).
    void applyArbitratedVolume() {
        int level;
        if (voiceActive) {
            if (voiceDacLevel < 0) voiceDacLevel = voiceVolume();
            level = voiceDacLevel;
        } else {
            voiceDacLevel = -1;
            level = musicAudible() ? musicVolume() : voiceVolume();
        }
        applyVolume(level);
        std::string src = sourceName();
        if (readText(audioSourcePath()) != src) writeText(audioSourcePath(), src);
        bool marker = ::access(musicActivePath().c_str(), F_OK) == 0;
        if (musicActive && !marker) writeText(musicActivePath(), "1");
        else if (!musicActive && marker) ::unlink(musicActivePath().c_str());
    }

    void restoreVolume() { applyArbitratedVolume(); }

    void showVolume() {
        if (musicAudible()) showTransient(std::to_string(musicVolume()), 2, true);
        else showTransient(autoMode() ? "Auto" : std::to_string(manualVolume()), 2, true);
    }

    void musicStep(int delta) {
        int value = std::max(0, std::min(100, musicVolume() + delta));
        saveMusicVolume(value);
        applyArbitratedVolume();
        log("music volume step: music_volume=" + std::to_string(value) + " source=" + sourceName());
        showVolume();
    }

    // Dial model for voice/IDLE: 0 <-> 10 <-> ... <-> 100 <-> AUTO (AUTO sits at 110).
    // While MUSIC is the audible source, +/- changes music-volume instead and
    // never touches voice manual-volume or voice AUTO mode. During VOICE, explicit
    // +/- updates the latched voice DAC level.
    void volumeUp() {
        if (musicAudible()) { musicStep(10); return; }
        if (autoMode()) {
            log("volume up in AUTO: already at top, stays AUTO");
            showVolume();
            return;
        }
        int base = manualVolume();
        if (base >= 100) {
            saveVolume("AUTO");
            voiceDacLevel = voiceVolume();
            applyArbitratedVolume();
        } else {
            int value = std::min(100, base + 10);
            saveManualVolume(value);
            saveVolume(std::to_string(value));
            voiceDacLevel = voiceVolume();
            applyArbitratedVolume();
        }
        log("volume up: " + readText(volumePath()) + " manual=" + std::to_string(manualVolume()));
        showVolume();
    }

    void volumeDown() {
        if (musicAudible()) { musicStep(-10); return; }
        if (autoMode()) {
            // One step below AUTO (110) is 100; further taps step 90, 80, ..., 0.
            saveManualVolume(100);
            saveVolume("100");
            voiceDacLevel = voiceVolume();
            applyArbitratedVolume();
            log("volume down from AUTO: -> 100");
            showVolume();
            return;
        }
        int value = std::max(0, manualVolume() - 10);
        saveManualVolume(value);
        saveVolume(std::to_string(value));
        voiceDacLevel = voiceVolume();
        applyArbitratedVolume();
        log("volume down: " + readText(volumePath()) + " manual=" + std::to_string(manualVolume()));
        showVolume();
    }

    void handleInput(int number) {
        int &fd = number == 0 ? event0 : event2;
        input_event event{};
        ssize_t done = 0;
        while ((done = ::read(fd, &event, sizeof(event))) == static_cast<ssize_t>(sizeof(event))) {
            if (event.type != EV_KEY) continue;
            // Mute is a latching push-button switch: one click latches it closed
            // (GPIO low, EV_KEY value=1) and the next unlatches it open (value=0).
            if (number == 0 && event.code == 116 && (event.value == 0 || event.value == 1)) {
                setMute(event.value == 1);
            }
            if (number == 2) {
                if (event.code == 139) {
                    if (event.value == 1) {
                        if (!testMode) runCommand({baseDir() + "/night-guard.sh", "grant"});
                        actionVolumeHeld = true;
                        heldAutoShown = -1;
                        log("action button pressed: showing AUTO target");
                        showHeldAutoTarget();
                    } else if (event.value == 0 && actionVolumeHeld) {
                        actionVolumeHeld = false;
                        log("action button released");
                        showVolume();
                    }
                } else if (event.value == 1) {
                    if (event.code == 115) volumeUp();
                    else if (event.code == 114) volumeDown();
                }
            }
        }
        if ((done < 0 && errno != EAGAIN && errno != EWOULDBLOCK) || done == 0) {
            actionVolumeHeld = false;
            ::close(fd);
            fd = -1;
        }
    }

    std::string status() {
        std::ostringstream output;
        output << "OK muted=" << (muted() ? 1 : 0)
               << " mode=" << (autoMode() ? "AUTO" : std::to_string(manualVolume()))
               << " auto_target=" << autoTarget()
               << " inputs=" << ((event0 >= 0 && event2 >= 0) ? 1 : 0)
               << " display=";
        switch (displayMode) {
            case Mode::Clock: output << "CLOCK"; break; case Mode::Armed: output << "ARMED"; break;
            case Mode::Busy: output << "BUSY"; break; case Mode::Play: output << "PLAY"; break;
            case Mode::Volume: output << "VOLUME"; break; case Mode::Text: output << "TEXT"; break;
            case Mode::Raw: output << "RAW"; break;
        }
        output << " generation=" << displayGeneration
               << " source=" << sourceName()
               << " music_active=" << (musicActive ? 1 : 0)
               << " voice=" << (voiceActive ? 1 : 0)
               << " music_volume=" << musicVolume()
               << " voice_volume=" << voiceVolume()
               << " manual_volume=" << manualVolume()
               << " voice_mode=" << (autoMode() ? "AUTO" : "MANUAL")
               << " voice_gen=" << voiceGeneration
               << " dac=" << (lastDacLevel >= 0 ? lastDacLevel : voiceVolume());
        return output.str();
    }

    std::string request(const std::string &line) {
        ControlRequest req = parseControlRequest(line);
        switch (req.kind) {
            case ControlRequest::Kind::EmptyError:
            case ControlRequest::Kind::UnknownError:
                return req.error;
            case ControlRequest::Kind::Ping:
                return "OK pong";
            case ControlRequest::Kind::Status:
            case ControlRequest::Kind::VolumeGet:
            case ControlRequest::Kind::MusicStatus:
            case ControlRequest::Kind::VoiceStatus:
            case ControlRequest::Kind::DisplayStatus:
                return status();
            case ControlRequest::Kind::MuteGet:
                return std::string("OK muted=") + (muted() ? "1" : "0");
            case ControlRequest::Kind::MuteToggle:
                setMute(!muted());
                return std::string("OK muted=") + (muted() ? "1" : "0");
            case ControlRequest::Kind::MuteSet:
                setMute(req.mute_value);
                return std::string("OK muted=") + (muted() ? "1" : "0");
            case ControlRequest::Kind::VolumeUp:
                volumeUp();
                return status();
            case ControlRequest::Kind::VolumeDown:
                volumeDown();
                return status();
            case ControlRequest::Kind::VolumeRestore:
                restoreVolume();
                return status();
            case ControlRequest::Kind::VolumeCandidate:
                writeText(autoTargetPath(), std::to_string(req.number));
                // AUTO may drive 0x4C ONLY in IDLE with AUTO voice mode: never
                // during music playback and never during voice chime/speech.
                if (autoMode() && !voiceActive && !musicActive) applyArbitratedVolume();
                return status();
            case ControlRequest::Kind::VolumeSet:
                // Explicit voice volume (voice/manual-volume); arbitration decides
                // whether it applies to 0x4C now or once voice/music finishes.
                if (req.text == "AUTO") {
                    saveVolume("AUTO");
                } else {
                    saveManualVolume(req.number);
                    saveVolume(std::to_string(req.number));
                }
                voiceDacLevel = voiceVolume();
                applyArbitratedVolume();
                showVolume();
                return status();
            case ControlRequest::Kind::MusicStart:
                if (req.has_value) saveMusicVolume(req.number);
                musicActive = true;
                applyArbitratedVolume();
                return status();
            case ControlRequest::Kind::MusicStop:
                musicActive = false;
                applyArbitratedVolume();
                return status();
            case ControlRequest::Kind::MusicSet:
                saveMusicVolume(req.number);
                applyArbitratedVolume();
                if (musicAudible()) showVolume();
                return status();
            case ControlRequest::Kind::MusicUp:
                musicStep(10);
                return status();
            case ControlRequest::Kind::MusicDown:
                musicStep(-10);
                return status();
            case ControlRequest::Kind::VoiceStart:
                voiceActive = true;
                ++voiceGeneration;
                applyArbitratedVolume();
                return status();
            case ControlRequest::Kind::VoiceEnd:
                // Stale END from an older voice phase never cancels newer voice.
                if (req.has_voice_gen && req.voice_gen != voiceGeneration) return status();
                voiceActive = false;
                applyArbitratedVolume();
                return status();
            case ControlRequest::Kind::DisplayClock:
                beginClock();
                return "OK display=CLOCK";
            case ControlRequest::Kind::DisplayNumeric:
                setNumericMode(req.numeric == ControlRequest::Numeric::Armed ? Mode::Armed
                             : req.numeric == ControlRequest::Numeric::Busy ? Mode::Busy : Mode::Play,
                             req.parameter);
                return "OK";
            case ControlRequest::Kind::DisplayVolume:
                showTransient(req.text, req.number, true);
                return "OK display=VOLUME";
            case ControlRequest::Kind::DisplayText:
                showTransient(req.text, req.number, false);
                return "OK display=TEXT";
            case ControlRequest::Kind::DisplayRaw:
                showRaw(req.masks, req.number);
                return "OK display=RAW";
        }
        return "ERR unknown command";
    }

    void acceptClient() {
        int client = ::accept(socketFd, nullptr, nullptr);
        if (client < 0) return;
        timeval timeout{0, 200000};
        ::setsockopt(client, SOL_SOCKET, SO_RCVTIMEO, &timeout, sizeof(timeout));
        char buffer[4097];
        ssize_t done = ::recv(client, buffer, sizeof(buffer) - 1, 0);
        if (done > 0) {
            buffer[done] = 0;
            std::string response = request(std::string(buffer, done)) + "\n";
            ssize_t ignored = ::send(client, response.data(), response.size(), MSG_NOSIGNAL);
            (void)ignored;
        }
        ::close(client);
    }
};

int client(int argc, char **argv) {
    std::string command;
    for (int index = 1; index < argc; ++index) {
        if (index > 1) command += " ";
        command += argv[index];
    }
    if (command.empty()) command = "STATUS";
    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) { std::cerr << "socket: " << std::strerror(errno) << "\n"; return 1; }
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    std::string path = socketPath();
    std::snprintf(address.sun_path, sizeof(address.sun_path), "%s", path.c_str());
    if (::connect(fd, reinterpret_cast<sockaddr *>(&address), sizeof(address)) < 0) {
        std::cerr << "control daemon unavailable: " << std::strerror(errno) << "\n";
        ::close(fd);
        return 1;
    }
    command += "\n";
    if (::send(fd, command.data(), command.size(), MSG_NOSIGNAL) != static_cast<ssize_t>(command.size())) {
        ::close(fd);
        return 1;
    }
    char buffer[4096];
    ssize_t done = ::recv(fd, buffer, sizeof(buffer) - 1, 0);
    ::close(fd);
    if (done <= 0) return 1;
    buffer[done] = 0;
    std::cout << buffer;
    return std::strncmp(buffer, "OK", 2) == 0 ? 0 : 2;
}

#endif  // HERMES_CONTROL_LIB_ONLY

}  // namespace

#ifndef HERMES_CONTROL_LIB_ONLY
int main(int argc, char **argv) {
    if (argc >= 2 && std::string(argv[1]) == "--daemon") {
        bool inputs = !(argc >= 3 && std::string(argv[2]) == "--no-input");
        std::signal(SIGTERM, onSignal);
        std::signal(SIGINT, onSignal);
        std::signal(SIGPIPE, SIG_IGN);
        Daemon daemon(inputs);
        if (!daemon.initialize()) return 1;
        daemon.run();
        return 0;
    }
    return client(argc, argv);
}
#endif
