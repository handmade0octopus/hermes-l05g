#define AUTO_VOLUME_LIB_ONLY
#include "../src/auto-volume-local.cpp"

#include <atomic>
#include <cassert>
#include <chrono>
#include <csignal>
#include <cmath>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <filesystem>
#include <iostream>
#include <mutex>
#include <poll.h>
#include <random>
#include <string>
#include <sys/wait.h>
#include <thread>
#include <vector>

static double rmsForDb(double db) { return 32768.0 * std::pow(10.0, db / 20.0); }

static void runSeconds(AutoVolumeLocalEstimator &est, double rms, double dc_ratio, bool bg,
                       double start_t, double seconds, std::vector<int> &out) {
    for (double t = start_t; t < start_t + seconds - 1e-9; t += 0.2) {
        double abs_mean = dc_ratio * rms;
        auto target = est.observeFrame(rms, abs_mean, t, bg);
        if (target.has_value()) out.push_back(*target);
    }
}

// Appends stereo S32_LE samples where channel 0 = v0 and channel 1 = v1.
static void appendStereoSamples(std::vector<uint8_t> &buf, size_t count, int32_t v0, int32_t v1) {
    for (size_t i = 0; i < count; ++i) {
        for (int b = 0; b < 4; ++b) buf.push_back(static_cast<uint8_t>((v0 >> (b * 8)) & 0xff));
        for (int b = 0; b < 4; ++b) buf.push_back(static_cast<uint8_t>((v1 >> (b * 8)) & 0xff));
    }
}

static bool writeTestFile(const std::string &path, const std::string &content) {
    FILE *f = std::fopen(path.c_str(), "wb");
    if (!f) return false;
    size_t n = std::fwrite(content.data(), 1, content.size(), f);
    std::fclose(f);
    return n == content.size();
}

static int startUnixListener(const std::string &path) {
    ::unlink(path.c_str());
    int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
    assert(fd >= 0);
    sockaddr_un addr{};
    addr.sun_family = AF_UNIX;
    std::snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", path.c_str());
    assert(::bind(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) == 0);
    assert(::listen(fd, 64) == 0);
    return fd;
}

static void appendU32LE(std::vector<uint8_t> &out, uint32_t u) {
    out.push_back(static_cast<uint8_t>(u & 0xff));
    out.push_back(static_cast<uint8_t>((u >> 8) & 0xff));
    out.push_back(static_cast<uint8_t>((u >> 16) & 0xff));
    out.push_back(static_cast<uint8_t>((u >> 24) & 0xff));
}

// End-to-end test of main() with a real AF_UNIX mock daemon socket:
// - hermes-audio-source=MUSIC and VOICE reset the window and emit no candidates;
// - switching hermes-audio-source to IDLE allows candidates after settle time;
// - raw PCM stdout passthrough is bit-for-bit identical across all phases.
static void testMainAudioSourceGate(const std::string &bin_path) {
    ::signal(SIGPIPE, SIG_IGN);
    namespace fs = std::filesystem;
    std::string root = "/tmp/avl-gate-" + std::to_string(::getpid());
    std::string base = root + "/base";
    std::string tmp = root + "/tmp";
    std::error_code ec;
    fs::remove_all(root, ec);
    fs::create_directories(base);
    fs::create_directories(tmp);
    assert(writeTestFile(base + "/volume-state", "AUTO\n"));
    assert(writeTestFile(base + "/auto-volume-config", "40 100 -60 -39\n"));
    assert(writeTestFile(tmp + "/hermes-display-state", "CLOCK 0\n"));
    assert(writeTestFile(tmp + "/hermes-audio-source", "MUSIC\n"));
    assert(writeTestFile(tmp + "/hermes-auto-volume-target", "40\n"));
    std::string sock_path = tmp + "/daemon.sock";
    int srv_fd = startUnixListener(sock_path);

    std::atomic<bool> stop_acceptor{false};
    std::vector<std::pair<std::string, double>> daemon_events;  // (line, monotonic ts)
    std::mutex daemon_mu;
    auto now_mono = []() {
        timespec ts{};
        clock_gettime(CLOCK_MONOTONIC, &ts);
        return static_cast<double>(ts.tv_sec) + static_cast<double>(ts.tv_nsec) * 1e-9;
    };
    std::thread acceptor([&]() {
        while (!stop_acceptor.load()) {
            pollfd pfd{};
            pfd.fd = srv_fd;
            pfd.events = POLLIN;
            int pr = ::poll(&pfd, 1, 50);
            if (pr <= 0) continue;
            int cfd = ::accept(srv_fd, nullptr, nullptr);
            if (cfd < 0) continue;
            std::string data;
            char b[512];
            ssize_t r;
            while ((r = ::read(cfd, b, sizeof(b))) > 0) data.append(b, static_cast<size_t>(r));
            ::close(cfd);
            size_t pos = 0;
            while (pos < data.size()) {
                size_t nl = data.find('\n', pos);
                std::string line = data.substr(pos, nl == std::string::npos ? std::string::npos : nl - pos);
                if (!line.empty()) {
                    std::lock_guard<std::mutex> lk(daemon_mu);
                    daemon_events.push_back({line, now_mono()});
                }
                if (nl == std::string::npos) break;
                pos = nl + 1;
            }
        }
    });

    int in_pipe[2], out_pipe[2];
    assert(::pipe(in_pipe) == 0 && ::pipe(out_pipe) == 0);
    std::string err_path = tmp + "/child-stderr.log";
    double t_start = now_mono();

    pid_t pid = ::fork();
    assert(pid >= 0);
    if (pid == 0) {
        ::dup2(in_pipe[0], STDIN_FILENO);
        ::dup2(out_pipe[1], STDOUT_FILENO);
        int efd = ::open(err_path.c_str(), O_WRONLY | O_CREAT | O_TRUNC, 0600);
        if (efd >= 0) { ::dup2(efd, STDERR_FILENO); ::close(efd); }
        ::close(in_pipe[0]); ::close(in_pipe[1]);
        ::close(out_pipe[0]); ::close(out_pipe[1]);
        ::close(srv_fd);
        execl(bin_path.c_str(), "auto-volume-local",
              "--base-dir", base.c_str(), "--tmp-dir", tmp.c_str(), "--sock", sock_path.c_str(),
              static_cast<char *>(nullptr));
        _exit(127);
    }

    ::close(in_pipe[0]);
    ::close(out_pipe[1]);

    // 15 seconds of continuous room noise (~ -47 dBFS RMS), 16 kHz stereo S32_LE.
    const double total_seconds = 15.0;
    const size_t total_stereo_samples = static_cast<size_t>(total_seconds * 16000);
    std::vector<uint8_t> all_input;
    all_input.reserve(total_stereo_samples * 8);
    std::mt19937 rng(4242);
    std::uniform_int_distribution<int32_t> amp(-40000000, 40000000);  // ~ +-610 int16 scale
    for (size_t i = 0; i < total_stereo_samples; ++i) {
        int32_t v = amp(rng);
        // Keep ~ -50 dBFS RMS (well below chime threshold 5000 and above -60 floor).
        int32_t scaled = static_cast<int32_t>((static_cast<int64_t>(v) * 40) / 100);
        appendU32LE(all_input, static_cast<uint32_t>(scaled));
        appendU32LE(all_input, static_cast<uint32_t>(scaled ^ 0x13579));
    }

    std::vector<uint8_t> out_received;
    std::atomic<bool> reader_err{false};
    std::thread reader([&]() {
        uint8_t rb[16384];
        ssize_t n;
        while ((n = ::read(out_pipe[0], rb, sizeof(rb))) != 0) {
            if (n < 0) {
                if (errno == EINTR) continue;
                reader_err = true;
                break;
            }
            out_received.insert(out_received.end(), rb, rb + n);
        }
    });

    size_t off = 0;
    auto write_some = [&](size_t len) {
        size_t end = std::min(len, all_input.size() - off);
        size_t sent = 0;
        while (sent < end) {
            ssize_t w = ::write(in_pipe[1], all_input.data() + off + sent, end - sent);
            if (w > 0) sent += static_cast<size_t>(w);
            else if (w < 0 && errno == EINTR) continue;
            else {
                if (w < 0 && errno == EPIPE) {
                    std::cerr << "FAIL: child closed stdin early (EPIPE) at elapsed="
                              << (now_mono() - t_start) << " s\n";
                    FILE *ef = std::fopen(err_path.c_str(), "rb");
                    if (ef) {
                        char eb[4096]; size_t en;
                        while ((en = std::fread(eb, 1, sizeof(eb), ef)) > 0)
                            std::fwrite(eb, 1, en, stderr);
                        std::fclose(ef);
                    }
                    std::exit(1);
                }
                break;
            }
        }
        off += end;
    };
    const size_t steps[] = {3199 * 8 + 3, 5, 1, 65537, 7, 1023, 9, 25601, 3, 32768};
    size_t step_idx = 0;
    double t_idle_start = 0;
    bool music_written = false, voice_written = false, idle_written = false;
    while (true) {
        double elapsed = now_mono() - t_start;
        if (!music_written && elapsed >= 2.5) {
            music_written = true;
            assert(writeTestFile(tmp + "/hermes-audio-source", "VOICE\n"));
        }
        if (!voice_written && elapsed >= 5.0) {
            voice_written = true;
            t_idle_start = now_mono();
            assert(writeTestFile(tmp + "/hermes-audio-source", "IDLE\n"));
        }
        if (!idle_written && elapsed >= total_seconds) {
            idle_written = true;
            break;
        }
        double target_bytes = std::min<double>(all_input.size(), (elapsed / total_seconds) * all_input.size());
        if (off < static_cast<size_t>(target_bytes)) {
            write_some(steps[step_idx++ % 10]);
        } else {
            std::this_thread::sleep_for(std::chrono::milliseconds(2));
        }
    }
    write_some(all_input.size() - off);
    ::close(in_pipe[1]);

    int status = 0;
    pid_t wpid = ::waitpid(pid, &status, 0);
    assert(wpid == pid);
    reader.join();
    stop_acceptor = true;
    acceptor.join();
    ::close(srv_fd);
    ::close(out_pipe[0]);
    ::unlink(sock_path.c_str());

    if (reader_err.load() || !WIFEXITED(status) || WEXITSTATUS(status) != 0) {
        std::cerr << "FAIL: reader_err=" << reader_err.load() << " child status=0x" << std::hex
                  << status << std::dec << " stderr:\n";
        FILE *ef = std::fopen(err_path.c_str(), "rb");
        if (ef) {
            char eb[4096]; size_t en;
            while ((en = std::fread(eb, 1, sizeof(eb), ef)) > 0) std::fwrite(eb, 1, en, stderr);
            std::fclose(ef);
        }
        std::exit(1);
    }
    assert(out_received.size() == all_input.size());
    assert(std::memcmp(out_received.data(), all_input.data(), all_input.size()) == 0);

    std::string err_txt;
    {
        FILE *f = std::fopen(err_path.c_str(), "rb");
        assert(f);
        char buf[4096];
        size_t n;
        while ((n = std::fread(buf, 1, sizeof(buf), f)) > 0) err_txt.append(buf, n);
        std::fclose(f);
    }
    size_t bg0_stats = 0, bg1_stats = 0, pos = 0;
    while (true) {
        size_t p = err_txt.find("bg=", pos);
        if (p == std::string::npos) break;
        if (p + 3 < err_txt.size() && err_txt[p + 3] == '0') ++bg0_stats;
        if (p + 3 < err_txt.size() && err_txt[p + 3] == '1') ++bg1_stats;
        pos = p + 3;
    }

    size_t cand_music_voice = 0, cand_idle = 0;
    {
        std::lock_guard<std::mutex> lk(daemon_mu);
        for (const auto &ev : daemon_events) {
            if (ev.first.rfind("VOLUME CANDIDATE ", 0) != 0) continue;
            // Ignore startup sync candidate sent in the first 0.2 s.
            if (ev.second - t_start < 0.2) continue;
            if (ev.second >= t_idle_start - 0.05) ++cand_idle;
            else ++cand_music_voice;
        }
    }
    std::cout << "audio-source gate e2e: passthrough " << out_received.size()
              << " B identical; MUSIC/VOICE candidates=" << cand_music_voice
              << " IDLE candidates=" << cand_idle << " bg=0 logs=" << bg0_stats
              << " bg=1 logs=" << bg1_stats << " (OK)\n";
    assert(cand_music_voice == 0);
    assert(cand_idle >= 1);
    assert(bg0_stats >= 2);   // MUSIC and VOICE phases logged background=false
    assert(bg1_stats >= 1);   // IDLE phase logged background=true

    fs::remove_all(root, ec);
    ::signal(SIGPIPE, SIG_DFL);
}

int main() {
    // Calibrated range: 40-100, floor -60 dBFS (quiet room), ceil -39 dBFS.
    // 1. Quiet room ~-59.5 dBFS stays at 40.
    {
        AutoVolumeLocalEstimator est;
        est.seedTarget(40);
        std::vector<int> out;
        runSeconds(est, rmsForDb(-59.5), 0.02, true, 100.0, 20.0, out);
        for (int v : out) assert(v >= 40 && v <= 100);
        assert(est.lastTarget().value_or(40) == 40);
        std::cout << "quiet (-59.5 dBFS) target=" << est.lastTarget().value() << " (OK)\n";
    }
    // 2. Loud laptop music ~-39.2 dBFS climbs to 100 from 40 with max step 20.
    {
        AutoVolumeLocalEstimator est;
        est.seedTarget(40);
        std::vector<int> out;
        runSeconds(est, rmsForDb(-39.2), 0.02, true, 100.0, 20.0, out);
        assert(!out.empty());
        assert(out.back() == 100);
        for (size_t i = 1; i < out.size(); ++i) {
            int diff = std::abs(out[i] - out[i - 1]);
            assert(diff <= 20 && diff >= 10);
            assert(out[i] >= 40 && out[i] <= 100);
        }
        std::cout << "laptop (-39.2 dBFS) target=" << out.back() << " (OK)\n";
        // Back to quiet returns to 40.
        runSeconds(est, rmsForDb(-59.5), 0.02, true, 120.0, 30.0, out);
        assert(out.back() == 40);
        std::cout << "recovery to quiet target=" << out.back() << " (OK)\n";
    }
    // 3. Dead line (digital zeros) and DC burst produce zero changes.
    {
        AutoVolumeLocalEstimator est;
        std::vector<int> out;
        runSeconds(est, 0.0, 0.0, true, 100.0, 30.0, out);
        assert(out.empty());
        double t = 130.0, dc = 18000.0;
        for (int i = 0; i < 150; ++i, dc *= 0.97, t += 0.2) {
            auto r = est.observeFrame(dc, dc * 0.98, t, true);
            if (r.has_value()) out.push_back(*r);
        }
        assert(out.empty());
        std::cout << "flatline + DC burst: 0 changes (OK)\n";
    }
    // 4. Loud speaker chime/TTS RMS 19355 with low DC ratio: 0 changes, then quiet -> 40.
    {
        AutoVolumeLocalEstimator est;
        est.seedTarget(40);
        std::vector<int> out;
        runSeconds(est, 19355.0, 0.05, true, 100.0, 8.0, out);
        assert(out.empty());
        runSeconds(est, rmsForDb(-59.5), 0.02, true, 108.0, 15.0, out);
        assert(out.empty());  // target stays at seeded 40 without emitting changes
        assert(est.lastTarget().value_or(40) == 40);
        std::cout << "chime/TTS burst rejected; quiet target=" << est.lastTarget().value_or(40) << " (OK)\n";
    }

    // 5. Calibration validation and field-calibrated scale (-60.5 .. -43.3 dBFS).
    {
        AutoVolumeLocalEstimator est;
        est.updateCalibration(80, 20, -60.0, -40.0);  // min >= max: rejected
        est.updateCalibration(-5, 50, -60.0, -40.0);  // negative min: rejected
        est.updateCalibration(40, 120, -60.0, -40.0); // max > 100: rejected
        est.updateCalibration(40, 100, -50.0, -55.0); // ceil <= floor: rejected
        est.updateCalibration(40, 100, -55.0, -53.0); // span <= 5 dB: rejected
        est.seedTarget(40);
        std::vector<int> out;
        runSeconds(est, rmsForDb(-62.0), 0.02, true, 100.0, 20.0, out);
        assert(est.lastTarget().value_or(40) == 40);

        est.updateCalibration(40, 100, -60.5, -43.3); // documented field calibration: accepted
        AutoVolumeLocalEstimator cal;
        cal.updateCalibration(40, 100, -60.5, -43.3);
        cal.seedTarget(40);
        runSeconds(cal, rmsForDb(-42.0), 0.02, true, 100.0, 25.0, out);
        assert(!out.empty() && out.back() == 100);
        std::cout << "calibration validation + field scale (-42 dBFS -> 100) (OK)\n";
    }

    // 6. REGRESSION: the 3200th sample completed from leftover bytes must emit a
    // frame immediately and reset frame_samples to 0 (previously skipped == 3200
    // and permanently stalled at 3201+).
    {
        StereoChannelAccumulator acc(3200, 2, 0);
        const int32_t v0 = 10000 * 65536;  // 655360000 fits in int32; scaled sample = 10000.0
        std::vector<uint8_t> one_frame;
        appendStereoSamples(one_frame, 3200, v0, 0);
        assert(one_frame.size() == 25600);

        // 3199 complete stereo samples + 5 leftover bytes: frame_samples=3199, leftover=5.
        auto f1 = acc.push(one_frame.data(), 3199 * 8 + 5);
        assert(f1.empty());
        assert(acc.totalSamples() == 3199);
        assert(acc.frameSamples() == 3199);
        assert(acc.leftoverBytes() == 5);

        // Next 3 bytes complete the leftover stereo frame -> sample #3200!
        auto f2 = acc.push(one_frame.data() + 3199 * 8 + 5, 3);
        assert(f2.size() == 1);                     // frame emitted immediately, no skip!
        assert(acc.totalFrames() == 1);
        assert(acc.totalSamples() == 3200);
        assert(acc.frameSamples() == 0);
        assert(acc.leftoverBytes() == 0);
        // Every one of the 3200 samples must equal 10000.0 for RMS to equal 10000.0:
        // proves the 5 leftover + 3 new bytes assembled the exact little-endian sample.
        assert(std::fabs(f2[0].rms - 10000.0) < 1e-6);
        assert(std::fabs(f2[0].abs_mean - 10000.0) < 1e-6);
        std::cout << "leftover-completed 3200th sample emitted immediately (regression OK)\n";

        // Extra trailing bytes beyond one frame: 8*3200 + 13 bytes -> 1 frame + 13 extra bytes.
        std::vector<uint8_t> chunk3;
        appendStereoSamples(chunk3, 3203, 8192 * 65536, 0);  // 3203 samples = 25624 bytes
        chunk3.resize(3200 * 8 + 13);
        size_t before = acc.totalSamples();
        auto f3 = acc.push(chunk3.data(), chunk3.size());
        // 13 extra bytes = 1 full stereo sample (8 B) + 5 leftover bytes.
        assert(acc.totalSamples() == before + 3200 + 1);
        assert(f3.size() == 1);
        assert(acc.frameSamples() == 1);
        assert(acc.leftoverBytes() == 5);
        assert(acc.leftoverBytes() < 8);
        std::cout << "extra trailing bytes beyond one frame handled deterministically (OK)\n";
    }

    // 7. Awkward/fragmented byte counts across many patterns and random chunking:
    // never stalls, never loses or duplicates a sample, emits all complete frames.
    {
        const size_t total_stereo_samples = 3200 * 12 + 2345;
        const int32_t ch0_val = 6000 * 65536;   // ch0 sample = 6000.0 (int16 scale)
        const int32_t ch1_val = -9000 * 65536;  // ch1 sample = -9000.0 (int16 scale)
        std::vector<uint8_t> stream;
        stream.reserve(total_stereo_samples * 8);
        appendStereoSamples(stream, total_stereo_samples, ch0_val, ch1_val);

        const size_t fixed_sizes[] = {1, 2, 3, 5, 7, 8, 9, 13, 63, 1023, 25601, 25613, 65535, 65537};
        for (size_t chunk_size : fixed_sizes) {
            StereoChannelAccumulator acc(3200, 2, 0);
            size_t emitted = 0;
            size_t pos = 0;
            while (pos < stream.size()) {
                size_t n = std::min(chunk_size, stream.size() - pos);
                auto frames = acc.push(stream.data() + pos, n);
                pos += n;
                emitted += frames.size();
                for (const auto &f : frames) {
                    assert(std::fabs(f.rms - 6000.0) < 1e-6);
                    assert(std::fabs(f.abs_mean - 6000.0) < 1e-6);
                    assert(std::fabs(f.window_rms - 6000.0) < 1e-6);
                }
                // Strict accounting invariants after EVERY chunk.
                assert(acc.leftoverBytes() < 8);
                assert(acc.frameSamples() < 3200);
                assert(acc.totalSamples() == pos / 8);
                assert(acc.leftoverBytes() == pos % 8);
                assert(acc.totalFrames() == acc.totalSamples() / 3200);
                assert(acc.frameSamples() == acc.totalSamples() % 3200);
                assert(emitted == acc.totalFrames());
            }
            assert(emitted == total_stereo_samples / 3200);
            assert(acc.frameSamples() == total_stereo_samples % 3200);
        }

        // Random chunk sizes with fixed seed, plus channel=1 extraction check.
        for (int seed = 1; seed <= 20; ++seed) {
            std::mt19937 rng(static_cast<unsigned>(seed));
            StereoChannelAccumulator acc(3200, 2, 1);  // listen on channel 1
            size_t emitted = 0;
            size_t pos = 0;
            while (pos < stream.size()) {
                size_t n = 1 + (rng() % 70000);  // includes tiny and >64 KiB chunks
                if (n > stream.size() - pos) n = stream.size() - pos;
                auto frames = acc.push(stream.data() + pos, n);
                pos += n;
                emitted += frames.size();
                for (const auto &f : frames) {
                    assert(std::fabs(f.rms - 9000.0) < 1e-6);
                    assert(std::fabs(f.abs_mean - 9000.0) < 1e-6);
                }
                assert(acc.leftoverBytes() == pos % 8);
                assert(acc.totalSamples() == pos / 8);
                assert(acc.totalFrames() == acc.totalSamples() / 3200);
                assert(acc.frameSamples() == acc.totalSamples() % 3200);
                assert(emitted == acc.totalFrames());
            }
        }
        std::cout << "fragmented byte streams: all complete frames consumed, zero stalls (OK)\n";
    }

    // 8. Audio source arbitration gate helper (hermes-audio-source).
    assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto(""));
    assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto("IDLE"));
    assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto("MUSIC"));
    assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto("VOICE"));
    assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto("UNKNOWN"));
    {
        AutoVolumeLocalEstimator est;
        est.seedTarget(40);
        std::vector<int> out;
        runSeconds(est, 18000.0, 0.05, false, 100.0, 10.0, out);
        assert(out.empty());
        assert(!est.hasDb());  // non-IDLE source resets window; no music dB recorded
        runSeconds(est, rmsForDb(-59.5), 0.02, true, 110.0, 8.0, out);
        assert(est.lastTarget().value_or(40) == 40);
        std::cout << "audioSourceAllowsAuto gate + non-IDLE window reset (OK)\n";
    }

    const char *bin = std::getenv("AUTO_VOLUME_TEST_BIN");
    if (bin && *bin) {
        testMainAudioSourceGate(bin);
    } else {
        std::cout << "NOTE: AUTO_VOLUME_TEST_BIN not set; skipped subprocess gate e2e\n";
    }

    std::cout << "ALL AUTO LOCAL ESTIMATOR TESTS PASSED\n";
    return 0;
}
