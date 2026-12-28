// Native / QEMU unit tests for L05G volume arbitration in hermes-control-daemon.cpp.
// Uses a throwaway sandbox under /tmp (verified by requireSafeTestPaths below) and
// testMode = true so no I2C, sysfs, ALSA, input or subprocess hardware is touched.

#define AUTO_VOLUME_LIB_ONLY
#include "../src/auto-volume-local.cpp"

#define main hermes_control_daemon_main
#include "../src/hermes-control-daemon.cpp"
#undef main

#include <cassert>
#include <filesystem>
#include <iostream>
#include <thread>

namespace fs = std::filesystem;

static std::string testRoot;

static std::string basePath() { return testRoot + "/base"; }
static std::string tmpPath() { return testRoot + "/tmp"; }
static std::string volumeStateFile() { return basePath() + "/volume-state"; }
static std::string manualVolumeFile() { return basePath() + "/manual-volume"; }
static std::string musicVolumeFile() { return basePath() + "/music-volume"; }
static std::string audioSourceFile() { return tmpPath() + "/hermes-audio-source"; }
static std::string musicActiveFile() { return tmpPath() + "/hermes-music-active"; }
static std::string autoTargetFile() { return tmpPath() + "/hermes-auto-volume-target"; }

static void requireSafeTestPaths() {
    const char *eb = std::getenv("HERMES_BASE_DIR");
    const char *et = std::getenv("HERMES_TMP_DIR");
    std::string bs = eb ? eb : "", ts = et ? et : "";
    if (bs.rfind("/tmp/", 0) != 0 || ts.rfind("/tmp/", 0) != 0 || bs == "/tmp" || ts == "/tmp" ||
        bs != basePath() || ts != tmpPath()) {
        std::cerr << "Refusing to run: HERMES_BASE_DIR/HERMES_TMP_DIR must point inside sandbox "
                  << testRoot << " under /tmp/ (got " << bs << ", " << ts << ")\n";
        std::exit(2);
    }
}

static void resetDirs() {
    std::error_code ec;
    fs::remove_all(testRoot, ec);
    fs::create_directories(basePath());
    fs::create_directories(tmpPath());
    ::setenv("HERMES_BASE_DIR", basePath().c_str(), 1);
    ::setenv("HERMES_TMP_DIR", tmpPath().c_str(), 1);
    ::unsetenv("HERMES_CONTROL_SOCKET");
    requireSafeTestPaths();
}

static std::string field(const std::string &statusLine, const std::string &key) {
    std::string needle = " " + key + "=";
    size_t pos = statusLine.find(needle);
    if (pos == std::string::npos) return "";
    pos += needle.size();
    size_t end = statusLine.find(' ', pos);
    return statusLine.substr(pos, end == std::string::npos ? std::string::npos : end - pos);
}

static void expectField(const std::string &st, const std::string &key, const std::string &expected) {
    std::string actual = field(st, key);
    if (actual != expected) {
        std::cerr << "FAIL field " << key << ": expected '" << expected << "' got '" << actual
                  << "'\n  status: " << st << "\n";
        std::exit(1);
    }
}

static void expectDac(Daemon &d, int expectedLevel, const std::string &what) {
    uint8_t expectedReg = expectedLevel == 0 ? 0xff : static_cast<uint8_t>(0x94 - expectedLevel);
    if (d.debugLastDacValue() != expectedLevel || d.debugLastTasValue() != expectedReg) {
        std::cerr << "FAIL DAC (" << what << "): expected level=" << expectedLevel << " reg=0x" << std::hex
                  << static_cast<int>(expectedReg) << std::dec << " got level=" << d.debugLastDacValue()
                  << " reg=0x" << std::hex << d.debugLastTasValue() << std::dec << "\n";
        std::exit(1);
    }
    std::string st = d.handleLine("STATUS");
    expectField(st, "dac", std::to_string(expectedLevel));
}

int main() {
    const char *custom_root = std::getenv("HERMES_ARBITRATION_TEST_ROOT");
    testRoot = (custom_root && custom_root[0]) ? custom_root
                                             : "/tmp/hermes-arb-test-" + std::to_string(::getpid());
    if (testRoot.rfind("/tmp/", 0) != 0 || testRoot == "/tmp") {
        std::cerr << "Refusing to run: sandbox root must be under /tmp/\n";
        return 2;
    }

    // --- Gate helper used by auto-volume-local.cpp ---
    assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto("IDLE"));
    assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto("MUSIC"));
    assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto("VOICE"));
    assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto(""));  // legacy daemon fallback

    // Parser checks for new commands.
    {
        ControlRequest mr = parseControlRequest("MUSIC SET 37");
        assert(mr.kind == ControlRequest::Kind::MusicSet && mr.number == 37);  // exact, not snapped
        assert(parseControlRequest("MUSIC OFF").kind == ControlRequest::Kind::MusicStop);
        assert(parseControlRequest("MUSIC START").kind == ControlRequest::Kind::MusicStart);
        assert(!parseControlRequest("MUSIC START").has_value);
        ControlRequest ms = parseControlRequest("MUSIC START 25");
        assert(ms.kind == ControlRequest::Kind::MusicStart && ms.has_value && ms.number == 25);
        assert(parseControlRequest("MUSIC SET 101").error == "ERR music volume value");
        assert(parseControlRequest("MUSIC SET -1").error == "ERR music volume value");
        assert(parseControlRequest("MUSIC BOGUS").error == "ERR music syntax");
        assert(parseControlRequest("VOICE START").kind == ControlRequest::Kind::VoiceStart);
        assert(parseControlRequest("VOICE BEGIN").kind == ControlRequest::Kind::VoiceStart);
        ControlRequest ve = parseControlRequest("VOICE END 12");
        assert(ve.kind == ControlRequest::Kind::VoiceEnd && ve.has_voice_gen && ve.voice_gen == 12);
        assert(parseControlRequest("VOICE END").kind == ControlRequest::Kind::VoiceEnd);
        assert(parseControlRequest("VOICE END abc").error == "ERR voice gen");
        assert(parseControlRequest("VOICE END -1").error == "ERR voice gen");
        assert(parseControlRequest("VOICE STATUS").kind == ControlRequest::Kind::VoiceStatus);
        assert(parseControlRequest("VOICE BOGUS").error == "ERR voice syntax");
    }

    // --- 1. Voice manual & AUTO baseline in IDLE ---
    resetDirs();
    {
        Daemon d(false, true);
        assert(d.initialize());
        expectField(d.handleLine("STATUS"), "source", "IDLE");
        expectField(d.handleLine("STATUS"), "voice_mode", "MANUAL");
        expectField(d.handleLine("STATUS"), "manual_volume", "60");
        expectDac(d, 60, "default IDLE manual 60");
        assert(readText(audioSourceFile()) == "IDLE");
        d.handleLine("VOLUME SET 40");
        expectDac(d, 40, "voice manual 40");
        expectField(d.handleLine("VOLUME SET AUTO"), "mode", "AUTO");
        expectField(d.handleLine("STATUS"), "voice_mode", "AUTO");
        expectDac(d, 50, "AUTO default target 50");
        d.handleLine("VOLUME CANDIDATE 55");
        expectDac(d, 60, "AUTO candidate snapped to 60 applied in IDLE AUTO");
        assert(readText(manualVolumeFile()) == "40");  // manual-volume never overwritten by AUTO

        // Extra: in manual (non-AUTO) IDLE, VOLUME CANDIDATE / VOLUME AUTO update
        // auto-target file ONLY and never touch DAC 0x4C or manual-volume.
        d.handleLine("VOLUME SET 40");
        int writesBefore = d.debugTasWrites();
        d.handleLine("VOLUME CANDIDATE 85");
        d.handleLine("VOLUME AUTO 95");
        expectDac(d, 40, "candidate never drives DAC in manual IDLE");
        assert(d.debugTasWrites() == writesBefore);
        assert(readText(manualVolumeFile()) == "40");
        assert(readText(volumeStateFile()) == "40");
        assert(field(d.handleLine("STATUS"), "auto_target") == "100" ||
               field(d.handleLine("STATUS"), "auto_target") == "90");
        // Last candidate was 95 -> snapStep10(95) = 100.
        assert(readText(autoTargetFile()) == "100");
    }
    std::cout << "1. IDLE manual/AUTO and manual-volume preservation OK\n";

    // --- 2-4. MUSIC playback, VOICE chime/TTS, MUSIC STOP, generation & latch ---
    resetDirs();
    {
        Daemon d(false, true);
        assert(d.initialize());
        d.handleLine("VOLUME SET 40");  // voice manual 40, manual-volume=40
        std::string st = d.handleLine("MUSIC START");
        expectField(st, "source", "MUSIC");
        expectField(st, "music_active", "1");
        expectField(st, "voice", "0");
        expectField(st, "music_volume", "20");  // safe default 20
        expectDac(d, 20, "music starts at safe 20");
        assert(readText(audioSourceFile()) == "MUSIC");
        assert(readText(musicActiveFile()) == "1");
        assert(readText(volumeStateFile()) == "40");  // voice state untouched by music!
        assert(readText(manualVolumeFile()) == "40");

        // AUTO candidates during music never touch DAC nor manual-volume (VOLUME CANDIDATE + VOLUME AUTO).
        int writesBefore = d.debugTasWrites();
        d.handleLine("VOLUME CANDIDATE 90");
        d.handleLine("VOLUME AUTO 100");
        expectDac(d, 20, "AUTO locked during music");
        assert(d.debugTasWrites() == writesBefore);  // literally zero I2C writes from AUTO
        assert(readText(manualVolumeFile()) == "40");

        // Set music volume exact 35, voice volume 60 during music: DAC stays music volume.
        expectField(d.handleLine("MUSIC SET 35"), "music_volume", "35");
        expectDac(d, 35, "music set 35 (exact, not snapped)");
        st = d.handleLine("VOLUME SET 60");
        expectField(st, "voice_volume", "60");
        expectField(st, "music_volume", "35");
        expectDac(d, 35, "voice VOLUME SET during music leaves DAC at music level");
        assert(readText(manualVolumeFile()) == "60");
        assert(readText(musicVolumeFile()) == "35");

        // Physical +/- (volumeUp/Down) during MUSIC change music-volume only.
        d.handleLine("VOLUME SET 40");  // keep voice at 40 for later checks
        std::string vsBefore = readText(volumeStateFile());
        std::string mvBefore = readText(manualVolumeFile());
        d.handleLine("MUSIC SET 33");
        d.handleLine("MUSIC UP");
        expectDac(d, 43, "MUSIC UP on exact 33 -> 43");
        d.handleLine("MUSIC DOWN");
        expectDac(d, 33, "MUSIC DOWN on 43 -> 33");
        d.handleLine("MUSIC SET 35");
        d.handleLine("MUSIC UP");
        expectDac(d, 45, "button +10 in MUSIC");
        d.handleLine("VOLUME UP");
        expectDac(d, 55, "button UP in MUSIC raises music-volume");
        expectField(d.handleLine("STATUS"), "voice_volume", "40");
        assert(readText(manualVolumeFile()) == "40");
        assert(readText(volumeStateFile()) == vsBefore);
        assert(readText(manualVolumeFile()) == mvBefore);

        // --- 3. Voice chime + TTS during music: music session stays active, voice DAC, AUTO locked ---
        st = d.handleLine("VOICE START");
        expectField(st, "source", "VOICE");
        expectField(st, "voice", "1");
        expectField(st, "music_active", "1");  // music session still alive (paused by voice)
        expectDac(d, 40, "voice DAC 40 during chime/TTS");
        assert(readText(audioSourceFile()) == "VOICE");
        std::string gen = field(st, "voice_gen");
        assert(!gen.empty() && gen != "0");

        d.handleLine("VOLUME CANDIDATE 90");
        d.handleLine("VOLUME AUTO 90");
        expectDac(d, 40, "AUTO locked during voice");
        assert(readText(musicVolumeFile()) == "55");  // music-volume never overwritten by voice/candidates
        // Changing AUTO target or candidate mid-voice does not pump DAC even in voice AUTO mode.
        d.handleLine("VOLUME SET AUTO");
        expectDac(d, 90, "explicit switch voice to AUTO uses current auto_target");
        d.handleLine("VOLUME CANDIDATE 30");
        expectDac(d, 90, "AUTO candidate during voice AUTO does NOT change voice DAC mid-speech");

        // Stale VOICE END (older phase finishing after a new chime started) is ignored.
        d.handleLine("VOICE START");  // e.g. next phase / new chime started
        std::string newGen = field(d.handleLine("STATUS"), "voice_gen");
        assert(newGen != gen);
        st = d.handleLine("VOICE END " + gen);
        expectField(st, "voice", "1");  // still voice
        expectDac(d, 90, "stale VOICE END ignored");
        assert(readText(audioSourceFile()) == "VOICE");

        // Extra: VOICE START during already-active voice keeps the SAME latched level
        // (latch resets only when voiceActive goes false, not on nested VOICE START).
        d.handleLine("VOLUME SET 50");  // manual voice 50 -> sets voiceDacLevel 50 explicitly
        std::string gen50 = field(d.handleLine("STATUS"), "voice_gen");
        (void)gen50;
        // Switch to AUTO via VOLUME SET AUTO (sets latch to current autoTarget=30), then candidate 75 updates
        // only auto_target; nested VOICE START must keep latched voice DAC, not recompute from new target.
        d.handleLine("VOLUME SET AUTO");
        expectDac(d, 30, "explicit VOLUME SET AUTO updates voice DAC to current auto_target 30");
        d.handleLine("VOLUME CANDIDATE 75");
        expectDac(d, 30, "candidate 75 updates auto_target only, latched voice DAC stays 30");
        d.handleLine("VOICE START");  // second VOICE START in same uninterrupted voice phase
        std::string gen3 = field(d.handleLine("STATUS"), "voice_gen");
        expectDac(d, 30, "nested VOICE START does NOT recompute latch from new auto_target");
        expectField(d.handleLine("STATUS"), "voice", "1");
        st = d.handleLine("VOICE END " + gen);
        expectField(st, "voice", "1");  // stale gen from phase start also ignored

        // Proper VOICE END returns to music at music_volume (55), resets latch to -1.
        st = d.handleLine("VOICE END " + gen3);
        expectField(st, "voice", "0");
        expectField(st, "source", "MUSIC");
        expectDac(d, 55, "return to music at music-volume after voice");
        assert(readText(musicVolumeFile()) == "55");
        assert(readText(audioSourceFile()) == "MUSIC");
        assert(::access(musicActiveFile().c_str(), F_OK) == 0);

        // After voice ended, a new VOICE START re-latches fresh voiceVolume() (candidate 75 snapped to 80).
        d.handleLine("VOICE START");
        expectDac(d, 80, "new voice phase after VOICE END latches fresh auto_target 80");
        d.handleLine("VOICE END");

        // --- 4. Music STOP restores voice mode (AUTO target applies immediately on IDLE) ---
        d.handleLine("VOLUME SET 40");  // voice manual 40 (DAC stays music 55 while music active)
        expectDac(d, 55, "still music before STOP");
        st = d.handleLine("MUSIC STOP");
        expectField(st, "music_active", "0");
        expectField(st, "source", "IDLE");
        expectDac(d, 40, "music STOP returns DAC to voice manual 40");
        assert(readText(audioSourceFile()) == "IDLE");
        assert(::access(musicActiveFile().c_str(), F_OK) != 0);
        assert(readText(volumeStateFile()) == "40");
        assert(readText(manualVolumeFile()) == "40");

        d.handleLine("MUSIC START 30");
        d.handleLine("VOLUME SET AUTO");
        expectDac(d, 30, "music still 30 while voice switched to AUTO during music");
        d.handleLine("MUSIC STOP");
        expectDac(d, 80, "IDLE AUTO applies stored auto_target 80 after music STOP");
        // Set candidate 60 in IDLE AUTO applies immediately.
        d.handleLine("VOLUME CANDIDATE 60");
        expectDac(d, 60, "IDLE AUTO applies candidate immediately after music stopped");
    }
    std::cout << "2-4. MUSIC / VOICE / STOP arbitration, latch, stale-gen and AUTO locks OK\n";

    // --- 5. MUSIC START during VOICE does not steal DAC; MUSIC STOP during VOICE keeps voice DAC ---
    resetDirs();
    {
        Daemon d(false, true);
        assert(d.initialize());
        d.handleLine("VOLUME SET 50");
        std::string st = d.handleLine("VOICE START");
        expectDac(d, 50, "voice starts at manual 50");
        st = d.handleLine("MUSIC START 25");
        expectField(st, "voice", "1");
        expectField(st, "music_active", "1");
        expectDac(d, 50, "music START during voice stays at voice DAC 50");
        assert(readText(audioSourceFile()) == "VOICE");
        assert(::access(musicActiveFile().c_str(), F_OK) == 0);
        st = d.handleLine("MUSIC STOP");
        expectField(st, "voice", "1");
        expectField(st, "music_active", "0");
        expectDac(d, 50, "music STOP during voice keeps voice DAC 50");
        assert(::access(musicActiveFile().c_str(), F_OK) != 0);
        st = d.handleLine("VOICE END");
        expectField(st, "source", "IDLE");
        expectDac(d, 50, "after voice END with music stopped, DAC stays voice 50");

        // Physical +/- during VOICE (music paused for voice) adjusts voice, not music.
        d.handleLine("MUSIC START 20");
        d.handleLine("VOICE START");
        d.handleLine("VOLUME DOWN");
        expectDac(d, 40, "button - during VOICE adjusts voice 50->40");
        expectField(d.handleLine("STATUS"), "music_volume", "20");  // music_volume untouched
        assert(readText(manualVolumeFile()) == "40");
        assert(readText(volumeStateFile()) == "40");

        // Aliases: MUSIC OFF stops session, VOICE BEGIN starts, VOICE STOP ends.
        d.handleLine("VOICE END");
        d.handleLine("MUSIC OFF");
        expectField(d.handleLine("STATUS"), "music_active", "0");
        d.handleLine("VOICE BEGIN");
        expectField(d.handleLine("STATUS"), "voice", "1");
        d.handleLine("VOICE STOP");
        expectField(d.handleLine("STATUS"), "voice", "0");

        // STATUS / MUSIC STATUS / VOICE STATUS are strictly read-only.
        int wBefore = d.debugTasWrites();
        std::string s1 = d.handleLine("STATUS");
        std::string s2 = d.handleLine("MUSIC STATUS");
        std::string s3 = d.handleLine("VOICE STATUS");
        assert(s1 == s2 && s2 == s3);
        assert(d.debugTasWrites() == wBefore);
        expectDac(d, 40, "STATUS read-only leaves DAC unchanged");
    }
    std::cout << "5. Overlapping MUSIC/VOICE transitions, aliases and button targeting OK\n";

    // --- 6. Persistence across daemon restart (music-volume file & music-active marker) ---
    resetDirs();
    {
        {
            Daemon d(false, true);
            assert(d.initialize());
            d.handleLine("MUSIC START 35");
        }
        Daemon d2(false, true);
        assert(d2.initialize());  // restoreVolume() on boot must respect musicActive marker
        expectField(d2.handleLine("STATUS"), "music_active", "1");
        expectField(d2.handleLine("STATUS"), "music_volume", "35");
        expectField(d2.handleLine("STATUS"), "source", "MUSIC");
        expectDac(d2, 35, "daemon restart restores music DAC when music session active");
        assert(readText(audioSourceFile()) == "MUSIC");

        // Marker removed by MUSIC STOP survives restart as IDLE.
        d2.handleLine("MUSIC STOP");
        assert(::access(musicActiveFile().c_str(), F_OK) != 0);
        Daemon d3(false, true);
        assert(d3.initialize());
        expectField(d3.handleLine("STATUS"), "music_active", "0");
        expectField(d3.handleLine("STATUS"), "music_volume", "35");  // music-volume file persists
        expectDac(d3, 60, "restart with music inactive restores default voice manual 60");
    }
    std::cout << "6. Persistence across daemon restart OK\n";

    // --- 7. Real AF_UNIX socket roundtrip with daemon.run() thread ---
    resetDirs();
    {
        Daemon d(false, true);
        assert(d.initialize());
        std::string expectedSock = tmpPath() + "/hermes-control.sock";
        assert(socketPath() == expectedSock);  // tmp_dir consistent for socket & markers
        assert(::access(expectedSock.c_str(), S_IRWXU) == 0 ||
               ::access(expectedSock.c_str(), F_OK) == 0);
        running = 1;
        std::thread th([&d]() { d.run(); });
        auto call = [](const std::string &cmd) -> std::string {
            int fd = ::socket(AF_UNIX, SOCK_STREAM, 0);
            assert(fd >= 0);
            sockaddr_un addr{};
            addr.sun_family = AF_UNIX;
            std::snprintf(addr.sun_path, sizeof(addr.sun_path), "%s", socketPath().c_str());
            assert(::connect(fd, reinterpret_cast<sockaddr *>(&addr), sizeof(addr)) == 0);
            std::string msg = cmd + "\n";
            assert(::send(fd, msg.data(), msg.size(), MSG_NOSIGNAL) == static_cast<ssize_t>(msg.size()));
            std::string out;
            char buf[1024];
            ssize_t n;
            while ((n = ::recv(fd, buf, sizeof(buf), 0)) > 0) out.append(buf, static_cast<size_t>(n));
            ::close(fd);
            while (!out.empty() && (out.back() == '\n' || out.back() == '\r')) out.pop_back();
            return out;
        };
        std::string r = call("MUSIC START 25");
        assert(r.rfind("OK ", 0) == 0);
        expectField(r, "music_volume", "25");
        expectDac(d, 25, "socket MUSIC START 25");
        call("VOLUME CANDIDATE 100");
        expectDac(d, 25, "socket AUTO candidate ignored in MUSIC");
        r = call("VOICE START");
        assert(r.find(" voice=1 ") != std::string::npos);
        expectDac(d, 60, "socket VOICE START switches DAC to voice 60");
        r = call("MUSIC SET bad");
        assert(r.rfind("ERR ", 0) == 0);
        r = call("PING");
        assert(r == "OK pong");
        running = 0;
        th.join();
        running = 1;
    }
    std::cout << "7. Real Unix socket request/response OK\n";

    // --- 8. tmp_dir consistency with auto-volume-local's hermes-audio-source gate ---
    resetDirs();
    {
        // Both daemon and auto-volume-local main() resolve tmp_dir from HERMES_TMP_DIR
        // (default /tmp) and read/write <tmp_dir>/hermes-audio-source.
        Daemon d(false, true);
        assert(d.initialize());
        assert(tmpDir() == tmpPath());
        assert(readText(tmpDir() + "/hermes-audio-source") == "IDLE");
        assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto(
            readText(tmpDir() + "/hermes-audio-source")));
        d.handleLine("MUSIC START");
        assert(readText(tmpDir() + "/hermes-audio-source") == "MUSIC");
        assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto(
            readText(tmpDir() + "/hermes-audio-source")));
        d.handleLine("VOICE START");
        assert(readText(tmpDir() + "/hermes-audio-source") == "VOICE");
        assert(!AutoVolumeLocalEstimator::audioSourceAllowsAuto(
            readText(tmpDir() + "/hermes-audio-source")));
        d.handleLine("VOICE END");
        d.handleLine("MUSIC STOP");
        assert(readText(tmpDir() + "/hermes-audio-source") == "IDLE");
        assert(AutoVolumeLocalEstimator::audioSourceAllowsAuto(
            readText(tmpDir() + "/hermes-audio-source")));
    }
    std::cout << "8. daemon tmp_dir markers match auto-volume-local paths OK\n";

    std::error_code ec;
    fs::remove_all(testRoot, ec);
    std::cout << "ALL VOLUME ARBITRATION TESTS PASSED\n";
    return 0;
}
