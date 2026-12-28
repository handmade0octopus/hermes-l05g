// Local AUTO playback volume estimator for the Xiaomi L05G speaker (C++17).
//
// Runs in the stream-mic.sh pipeline on the speaker:
//   arecord ... | auto-volume-local-armhf | nc <server-ip> <pcm-port>
// It forwards PCM bytes from stdin to stdout unchanged and with minimal delay
// (the token line is written straight to nc by stream-mic.sh before PCM), while
// estimating room background noise from one microphone channel. Volume targets
// are sent to the local Hermes control daemon via AF_UNIX (non-blocking) as
// "VOLUME CANDIDATE <n>", so the daemon retains exclusive ownership of the
// TAS5805 0x4C register and never overrides a manual volume chosen by buttons.

#include <algorithm>
#include <array>
#include <cerrno>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <cstring>
#include <deque>
#include <fcntl.h>
#include <optional>
#include <string>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#include <vector>

class AutoVolumeLocalEstimator {
public:
    struct Config {
        double window_seconds = 8.0;
        double frame_seconds = 0.2;
        double update_interval = 2.5;
        double minimum_settle_seconds = 6.0;
        double minimum_background_seconds = 1.5;
        int minimum_volume = 40;
        int maximum_volume = 100;
        // Default calibration (overridable at startup via env and live via
        // /data/hermes/auto-volume-config):
        // quiet room around -60 dBFS (p40) -> 40, louder room noise -> 100.
        double floor_db = -60.0;
        double ceil_db = -39.0;
        // Hysteresis in volume-target units around 10-wide steps (not dBFS,
        // despite the historical field name): no oscillation between steps.
        double hysteresis_db = 4.5;
        // Anything louder than ~-16.3 dBFS RMS is speaker TTS/chime or a
        // transient, never room background. It resets the window.
        double max_background_rms = 5000.0;
        int max_step = 20;
        size_t frame_samples = 3200;  // informational; 16000 Hz * 0.2 s
    };

    AutoVolumeLocalEstimator() : cfg_() {}
    explicit AutoVolumeLocalEstimator(const Config &cfg) : cfg_(cfg) {}

    void resetWindow(double now) {
        frames_.clear();
        gate_ts_.clear();
        dc_ts_.clear();
        settle_start_ = now;
        last_update_ = 0.0;
    }

    // One complete 0.2 s frame summarized by rms and |mean| on the int16 scale
    // (32768 = 0 dBFS). Returns a new volume target only when it changes.
    std::optional<int> observeFrame(double rms, double abs_mean, double now, bool background) {
        if (rms > cfg_.max_background_rms) background = false;
        if (!background) {
            resetWindow(now);
            return std::nullopt;
        }
        if (now - settle_start_ < cfg_.minimum_settle_seconds) return std::nullopt;

        prune(now);
        if (rms < 5.0) {
            gate_ts_.push_back(now);
        } else if (abs_mean > 0.45 * rms) {
            dc_ts_.push_back(now);
        } else {
            double db = 20.0 * std::log10(levelOrOne(rms) / 32768.0);
            frames_.push_back({now, db});
        }

        size_t minimum_frames = static_cast<size_t>(cfg_.minimum_background_seconds / cfg_.frame_seconds);
        size_t total = frames_.size() + gate_ts_.size() + dc_ts_.size();
        // Never chase filter step bursts or flatlined lines.
        if (total >= 15) {
            double non_acoustic = static_cast<double>(gate_ts_.size() + dc_ts_.size()) / static_cast<double>(total);
            if (non_acoustic > 0.85) return std::nullopt;
        }
        if (frames_.size() < minimum_frames) return std::nullopt;

        std::vector<double> ordered;
        ordered.reserve(frames_.size());
        for (const auto &f : frames_) ordered.push_back(f.second);
        std::sort(ordered.begin(), ordered.end());
        size_t idx = static_cast<size_t>(std::floor(ordered.size() * 0.4));
        if (idx >= ordered.size()) idx = ordered.size() - 1;
        double level_db = ordered[idx];
        last_db_ = level_db;
        have_db_ = true;

        if (last_update_ != 0.0 && now - last_update_ < cfg_.update_interval) return std::nullopt;
        last_update_ = now;

        double span = std::max(1e-6, cfg_.ceil_db - cfg_.floor_db);
        double fraction = std::min(1.0, std::max(0.0, (level_db - cfg_.floor_db) / span));
        double raw_target = cfg_.minimum_volume + fraction * (cfg_.maximum_volume - cfg_.minimum_volume);
        int desired_step = snap10(static_cast<int>(std::floor(raw_target / 10.0 + 0.5)) * 10);

        int target = desired_step;
        if (last_target_.has_value()) {
            if (std::fabs(raw_target - *last_target_) <= cfg_.hysteresis_db) {
                target = *last_target_;
            } else {
                int delta = std::max(-cfg_.max_step, std::min(cfg_.max_step, desired_step - *last_target_));
                target = *last_target_ + static_cast<int>(std::lround(delta / 10.0)) * 10;
                target = std::min(cfg_.maximum_volume, std::max(cfg_.minimum_volume, target));
            }
        }
        if (last_target_.has_value() && target == *last_target_) return std::nullopt;
        last_target_ = target;
        return target;
    }

    void seedTarget(int target) {
        if (!last_target_.has_value()) {
            target = std::min(cfg_.maximum_volume, std::max(cfg_.minimum_volume, ((target + 5) / 10) * 10));
            last_target_ = target;
        }
    }

    void updateCalibration(int min_v, int max_v, double floor_d, double ceil_d) {
        if (min_v < 0 || max_v > 100 || min_v >= max_v) return;
        if (!(ceil_d > floor_d + 5.0)) return;
        cfg_.minimum_volume = min_v;
        cfg_.maximum_volume = max_v;
        cfg_.floor_db = floor_d;
        cfg_.ceil_db = ceil_d;
    }

    std::optional<int> lastTarget() const { return last_target_; }
    double lastDb() const { return last_db_; }
    bool hasDb() const { return have_db_; }

    // Arbitration gate: the C++ control daemon writes hermes-audio-source into
    // tmp_dir (IDLE | MUSIC | VOICE). AUTO may observe room background and propose
    // candidates ONLY in IDLE; during music playback and voice (chime/speech)
    // the window is reset and DAC is never touched by AUTO. Empty content means
    // an older daemon without the source marker (backwards-compatible fallback).
    static bool audioSourceAllowsAuto(const std::string &source_file_content) {
        if (source_file_content.empty()) return true;
        return source_file_content == "IDLE";
    }

private:
    static double levelOrOne(double v) { return std::max(1.0, v); }

    int snap10(int v) const {
        int min_v = cfg_.minimum_volume;
        int max_v = cfg_.maximum_volume;
        v = ((v + 5) / 10) * 10;
        return std::min(max_v, std::max(min_v, v));
    }

    void prune(double now) {
        double oldest = now - cfg_.window_seconds;
        while (!frames_.empty() && frames_.front().first < oldest) frames_.pop_front();
        while (!gate_ts_.empty() && gate_ts_.front() < oldest) gate_ts_.pop_front();
        while (!dc_ts_.empty() && dc_ts_.front() < oldest) dc_ts_.pop_front();
    }

    Config cfg_;
    std::deque<std::pair<double, double>> frames_;
    std::deque<double> gate_ts_;
    std::deque<double> dc_ts_;
    double settle_start_ = 0.0;
    double last_update_ = 0.0;
    double last_db_ = 0.0;
    bool have_db_ = false;
    std::optional<int> last_target_;
};

struct PcmFrameStats {
    double rms;
    double abs_mean;
    double window_rms;
};

// Byte-stream framer for multi-channel S32_LE PCM arriving in arbitrary-sized
// chunks (pipes deliver partial stereo frames and extra trailing bytes).
//
// Every byte is buffered into `pending_` until one full interleaved sample frame
// (`channels_ * 4` bytes) is present; all samples, including a sample completed
// from leftover bytes, pass through the SAME addSample() frame-boundary check.
// This prevents the classic bug where the 3200th sample completed from leftover
// bytes skipped `== 3200` and left frame_samples stuck at 3201+ forever.
class StereoChannelAccumulator {
public:
    // Default 16000 Hz * 0.2 s = 3200 mono samples per analysis frame.
    StereoChannelAccumulator(size_t samples_per_frame = 3200, size_t channels = 2, size_t channel = 0)
        : samples_per_frame_(samples_per_frame ? samples_per_frame : 3200),
          channels_(channels >= 1 && channels <= 4 ? channels : 2),
          channel_(channel < (channels >= 1 && channels <= 4 ? channels : 2) ? channel : 0) {}

    // Consumes `size` bytes and returns one PcmFrameStats per completed frame.
    // leftoverBytes() is always < channels()*4 after every call.
    std::vector<PcmFrameStats> push(const uint8_t *data, size_t size) {
        std::vector<PcmFrameStats> out;
        out.reserve(4);
        const size_t stride = channels_ * sizeof(int32_t);
        for (size_t i = 0; i < size; ++i) {
            pending_[pending_bytes_++] = data[i];
            if (pending_bytes_ >= stride) {
                int32_t v = 0;
                std::memcpy(&v, pending_.data() + channel_ * sizeof(int32_t), sizeof(v));
                pending_bytes_ = 0;
                addSample(static_cast<double>(v) / 65536.0, out);
            }
        }
        return out;
    }

    void resetWindowStats() {
        window_sq_sum_ = 0.0;
        window_samples_ = 0;
    }

    size_t leftoverBytes() const { return pending_bytes_; }
    size_t frameSamples() const { return frame_samples_; }
    size_t totalSamples() const { return total_samples_; }
    size_t totalFrames() const { return total_frames_; }
    size_t strideBytes() const { return channels_ * sizeof(int32_t); }

private:
    void addSample(double sample, std::vector<PcmFrameStats> &out) {
        sum_ += sample;
        sq_sum_ += sample * sample;
        window_sq_sum_ += sample * sample;
        ++window_samples_;
        ++frame_samples_;
        ++total_samples_;
        // Generalized `frame_samples >= 3200` (for default 16 kHz / 0.2 s):
        // >= plus a drain loop guarantees no boundary sample can ever skip a
        // frame check or leave frame_samples_ above samples_per_frame_.
        while (frame_samples_ >= samples_per_frame_) {
            const double n = static_cast<double>(frame_samples_);
            const double rms = std::sqrt(sq_sum_ / n);
            const double abs_mean = std::fabs(sum_ / n);
            const double win_rms = window_samples_
                ? std::sqrt(window_sq_sum_ / static_cast<double>(window_samples_))
                : rms;
            out.push_back({rms, abs_mean, win_rms});
            ++total_frames_;
            frame_samples_ = 0;
            sum_ = 0.0;
            sq_sum_ = 0.0;
        }
    }

    size_t samples_per_frame_;
    size_t channels_;
    size_t channel_;
    std::array<uint8_t, 16> pending_{};
    size_t pending_bytes_ = 0;
    size_t frame_samples_ = 0;
    size_t total_samples_ = 0;
    size_t total_frames_ = 0;
    double sum_ = 0.0;
    double sq_sum_ = 0.0;
    double window_sq_sum_ = 0.0;
    size_t window_samples_ = 0;
};

#ifndef AUTO_VOLUME_LIB_ONLY

static double monotonicSeconds() {
    timespec ts{};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return static_cast<double>(ts.tv_sec) + static_cast<double>(ts.tv_nsec) * 1e-9;
}

static std::string readTrimmed(const std::string &path, size_t limit = 256) {
    int fd = ::open(path.c_str(), O_RDONLY | O_NONBLOCK);
    if (fd < 0) return "";
    char buf[257];
    ssize_t n = ::read(fd, buf, std::min(limit, sizeof(buf) - 1));
    ::close(fd);
    if (n <= 0) return "";
    std::string s(buf, static_cast<size_t>(n));
    while (!s.empty() && (s.back() == '\n' || s.back() == '\r' || s.back() == ' ' || s.back() == '\t')) s.pop_back();
    size_t start = 0;
    while (start < s.size() && (s[start] == ' ' || s[start] == '\t')) ++start;
    return s.substr(start);
}

static std::string envOr(const char *name, const char *fallback) {
    const char *value = std::getenv(name);
    return (value && value[0]) ? std::string(value) : std::string(fallback);
}

static bool parseLongEnv(const char *name, long fallback, long &out) {
    const char *value = std::getenv(name);
    if (!value || !value[0]) { out = fallback; return true; }
    char *end = nullptr;
    long parsed = std::strtol(value, &end, 10);
    if (!end || *end != '\0') return false;
    out = parsed;
    return true;
}

static double parseDoubleEnv(const char *name, double fallback) {
    const char *value = std::getenv(name);
    if (!value || !value[0]) return fallback;
    char *end = nullptr;
    double parsed = std::strtod(value, &end);
    if (!end || *end != '\0') return fallback;
    return parsed;
}

// Sends command to local daemon over AF_UNIX without ever blocking audio.
static void sendLocalNonBlocking(const std::string &sock_path, const std::string &command) {
    int fd = ::socket(AF_UNIX, SOCK_STREAM | SOCK_NONBLOCK, 0);
    if (fd < 0) return;
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", sock_path.c_str());
    int rc = ::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr));
    if (rc < 0 && errno != EINPROGRESS && errno != EAGAIN && errno != EWOULDBLOCK) {
        ::close(fd);
        return;
    }
    std::string msg = command + "\n";
    ssize_t ignored = ::send(fd, msg.data(), msg.size(), MSG_NOSIGNAL | MSG_DONTWAIT);
    (void)ignored;
    ::close(fd);
}

static bool writeAll(int fd, const char *data, size_t size) {
    while (size > 0) {
        ssize_t n = ::write(fd, data, size);
        if (n > 0) {
            data += n;
            size -= static_cast<size_t>(n);
        } else if (n < 0 && errno == EINTR) {
            continue;
        } else {
            return false;
        }
    }
    return true;
}

int main(int argc, char **argv) {
    std::string base_dir = envOr("HERMES_BASE_DIR", "/data/hermes");
    std::string tmp_dir = envOr("HERMES_TMP_DIR", "/tmp");
    std::string sock_path = envOr("HERMES_CONTROL_SOCKET", "");
    int duration_sec = 0;  // 0 = run until stdin EOF (used by tests)
    for (int i = 1; i < argc; ++i) {
        std::string arg = argv[i];
        if (arg == "--base-dir" && i + 1 < argc) base_dir = argv[++i];
        else if (arg == "--tmp-dir" && i + 1 < argc) tmp_dir = argv[++i];
        else if (arg == "--sock" && i + 1 < argc) sock_path = argv[++i];
        else if (arg == "--duration" && i + 1 < argc) duration_sec = std::atoi(argv[++i]);
    }
    // Keep the control socket next to the other tmp_dir markers unless explicitly set.
    if (sock_path.empty()) sock_path = tmp_dir + "/hermes-control.sock";

    long rate_l = 16000, channels_l = 2, channel_l = 0;
    long min_l = 40, max_l = 100;
    if (!parseLongEnv("HERMES_MIC_RATE", 16000, rate_l) || rate_l < 1000 || rate_l > 384000) rate_l = 16000;
    if (!parseLongEnv("HERMES_MIC_CHANNELS", 2, channels_l) || channels_l < 1 || channels_l > 4) channels_l = 2;
    if (!parseLongEnv("HERMES_MIC_CHANNEL", 0, channel_l) || channel_l < 0 || channel_l >= channels_l) channel_l = 0;
    if (!parseLongEnv("HERMES_AUTO_VOLUME_MIN", 40, min_l) || min_l < 0 || min_l > 100) min_l = 40;
    if (!parseLongEnv("HERMES_AUTO_VOLUME_MAX", 100, max_l) || max_l < 0 || max_l > 100) max_l = 100;
    double floor_d = parseDoubleEnv("HERMES_AUTO_VOLUME_FLOOR_DB", -60.0);
    double ceil_d = parseDoubleEnv("HERMES_AUTO_VOLUME_CEIL_DB", -39.0);

    AutoVolumeLocalEstimator::Config cfg;
    cfg.frame_samples = static_cast<size_t>(rate_l / 5);  // 0.2 s at HERMES_MIC_RATE
    cfg.frame_seconds = static_cast<double>(cfg.frame_samples) / static_cast<double>(rate_l);
    cfg.minimum_volume = static_cast<int>(min_l);
    cfg.maximum_volume = static_cast<int>(max_l);
    cfg.floor_db = floor_d;
    cfg.ceil_db = ceil_d;
    AutoVolumeLocalEstimator estimator(cfg);

    std::string saved_target = readTrimmed(tmp_dir + "/hermes-auto-volume-target");
    if (!saved_target.empty()) {
        char *end = nullptr;
        long parsed = std::strtol(saved_target.c_str(), &end, 10);
        if (end && *end == '\0' && parsed >= 0 && parsed <= 100) estimator.seedTarget(static_cast<int>(parsed));
    }
    double start_time = monotonicSeconds();
    // Sync daemon target and TAS5805 register with seeded/clamped start target now.
    if (readTrimmed(base_dir + "/volume-state") == "AUTO") {
        sendLocalNonBlocking(sock_path, "VOLUME CANDIDATE " + std::to_string(estimator.lastTarget().value_or(40)));
    }

    StereoChannelAccumulator accumulator(cfg.frame_samples, static_cast<size_t>(channels_l),
                                        static_cast<size_t>(channel_l));
    std::array<uint8_t, 65536> buf{};
    double last_log = 0.0;
    double last_cfg_check = 0.0;
    std::string config_path = base_dir + "/auto-volume-config";

    while (true) {
        ssize_t n = ::read(STDIN_FILENO, buf.data(), buf.size());
        if (n > 0) {
            size_t size = static_cast<size_t>(n);
            // Forward raw PCM to nc unchanged first; never delay KWS audio.
            if (!writeAll(STDOUT_FILENO, reinterpret_cast<const char *>(buf.data()), size)) return 0;

            std::vector<PcmFrameStats> frames = accumulator.push(buf.data(), size);
            for (const auto &f : frames) {
                double now = monotonicSeconds();
                if (now - last_cfg_check >= 1.0) {
                    last_cfg_check = now;
                    std::string cfg_text = readTrimmed(config_path);
                    int min_v = cfg.minimum_volume, max_v = cfg.maximum_volume;
                    double floor_live = cfg.floor_db, ceil_live = cfg.ceil_db;
                    if (std::sscanf(cfg_text.c_str(), "%d %d %lf %lf", &min_v, &max_v, &floor_live, &ceil_live) == 4) {
                        estimator.updateCalibration(min_v, max_v, floor_live, ceil_live);
                    }
                }
                bool is_auto = (readTrimmed(base_dir + "/volume-state") == "AUTO");
                bool not_muted = (::access((base_dir + "/mic-muted").c_str(), F_OK) != 0);
                bool background_display = (readTrimmed(tmp_dir + "/hermes-display-state").rfind("CLOCK", 0) == 0);
                bool source_idle = AutoVolumeLocalEstimator::audioSourceAllowsAuto(
                    readTrimmed(tmp_dir + "/hermes-audio-source"));
                // When background is false (non-IDLE source, non-AUTO mode, muted or
                // display active), observeFrame resets the estimator window so stale
                // music/voice audio levels are never reused once IDLE returns.
                bool background = is_auto && not_muted && background_display && source_idle;
                auto target = estimator.observeFrame(f.rms, f.abs_mean, now, background);
                if (target.has_value()) {
                    sendLocalNonBlocking(sock_path, "VOLUME CANDIDATE " + std::to_string(*target));
                    std::fprintf(stderr, "AUTO local target=%d (%.1f dBFS, rms=%.0f)\n", *target, estimator.lastDb(), f.rms);
                    std::fflush(stderr);
                }
                if (now - last_log >= 2.0) {
                    last_log = now;
                    std::fprintf(stderr, "AUTO local stats db=%.1f win_rms=%.0f target=%d bg=%d\n",
                                 estimator.hasDb() ? estimator.lastDb() : 0.0,
                                 f.window_rms, estimator.lastTarget().value_or(-1), background ? 1 : 0);
                    std::fflush(stderr);
                    accumulator.resetWindowStats();
                }
            }
        } else if (n == 0) {
            break;  // EOF: arecord ended, exit so pipeline can restart
        } else if (errno != EINTR) {
            break;
        }
        if (duration_sec > 0 && monotonicSeconds() - start_time >= duration_sec) break;
    }
    return 0;
}

#endif  // AUTO_VOLUME_LIB_ONLY
