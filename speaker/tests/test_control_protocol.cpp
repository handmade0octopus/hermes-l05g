#define HERMES_CONTROL_LIB_ONLY
#include "../src/hermes-control-daemon.cpp"

#include <array>
#include <cassert>
#include <iostream>
#include <string>

using Kind = ControlRequest::Kind;

static void expectErr(const std::string &line, const std::string &expected) {
    ControlRequest r = parseControlRequest(line);
    assert(r.error == expected);
    if (expected == "ERR empty") assert(r.kind == Kind::EmptyError);
    else assert(r.kind == Kind::UnknownError);
}

int main() {
    // Glyph map exact values and supported/unsupported letters.
    assert(glyph('0') == 0x3f);
    assert(glyph('9') == 0x6f);
    assert(glyph(' ') == 0x00);
    assert(glyph('-') == 0x40);
    assert(glyph('_') == 0x08);
    assert(glyph('A') == 0x77 && glyph('a') == 0x77);
    assert(glyph('u') == 0x1c);
    assert(glyph('t') == 0x78);
    assert(glyph('o') == 0x5c);
    assert(glyph('r') == 0x50);
    assert(glyph('R') == -1);   // uppercase R not in table
    assert(glyph('W') == -1);   // W not in 7-segment font
    assert(glyph('!') == -1);

    // Volume parsing and 10-step snapping.
    int v = -1;
    assert(parseVolume("0", v) && v == 0);
    assert(parseVolume("100", v) && v == 100);
    assert(!parseVolume("101", v));
    assert(!parseVolume("-1", v));
    assert(!parseVolume("+5", v));
    assert(!parseVolume("", v));
    assert(!parseVolume("1a", v));
    assert(snapStep10(0) == 0);
    assert(snapStep10(4) == 0);
    assert(snapStep10(5) == 10);
    assert(snapStep10(24) == 20);
    assert(snapStep10(25) == 30);
    assert(snapStep10(95) == 100);
    assert(snapStep10(105) == 100);

    // Text-to-segment masks (right-aligned for <=4 chars).
    std::array<uint8_t, 4> masks{};
    assert(masksForText("Auto", masks));
    assert((masks == std::array<uint8_t, 4>{0x77, 0x1c, 0x78, 0x5c}));
    assert(masksForText("90", masks));
    assert((masks == std::array<uint8_t, 4>{0x00, 0x00, 0x6f, 0x3f}));
    assert(!masksForText("", masks));
    assert(!masksForText("12345", masks));
    assert(!masksForText("R", masks));

    // Basic commands.
    expectErr("", "ERR empty");
    expectErr("   \n ", "ERR empty");
    expectErr("BOGUS", "ERR unknown command");
    assert(parseControlRequest("PING").kind == Kind::Ping);
    assert(parseControlRequest("STATUS").kind == Kind::Status);

    // Mute commands.
    assert(parseControlRequest("MUTE").kind == Kind::MuteGet);
    assert(parseControlRequest("MUTE GET").kind == Kind::MuteGet);
    assert(parseControlRequest("MUTE TOGGLE").kind == Kind::MuteToggle);
    for (const char *s : {"MUTE SET 1", "MUTE SET ON", "MUTE SET on"}) {
        ControlRequest r = parseControlRequest(s);
        assert(r.kind == Kind::MuteSet && r.mute_value);
    }
    for (const char *s : {"MUTE SET 0", "MUTE SET OFF", "MUTE SET off"}) {
        ControlRequest r = parseControlRequest(s);
        assert(r.kind == Kind::MuteSet && !r.mute_value);
    }
    expectErr("MUTE SET yes", "ERR mute value");
    expectErr("MUTE SET", "ERR mute syntax");
    expectErr("MUTE FOO", "ERR mute syntax");

    // Volume commands.
    assert(parseControlRequest("VOLUME").kind == Kind::VolumeGet);
    assert(parseControlRequest("VOLUME GET").kind == Kind::VolumeGet);
    assert(parseControlRequest("VOLUME UP").kind == Kind::VolumeUp);
    assert(parseControlRequest("VOLUME DOWN").kind == Kind::VolumeDown);
    assert(parseControlRequest("VOLUME RESTORE").kind == Kind::VolumeRestore);
    ControlRequest cand = parseControlRequest("VOLUME CANDIDATE 24");
    assert(cand.kind == Kind::VolumeCandidate && cand.number == 20);
    ControlRequest cand2 = parseControlRequest("VOLUME AUTO 25");
    assert(cand2.kind == Kind::VolumeCandidate && cand2.number == 30);
    expectErr("VOLUME CANDIDATE 101", "ERR volume target");
    expectErr("VOLUME CANDIDATE -3", "ERR volume target");
    expectErr("VOLUME CANDIDATE abc", "ERR volume target");
    expectErr("VOLUME CANDIDATE", "ERR volume syntax");
    ControlRequest vauto = parseControlRequest("VOLUME SET AUTO");
    assert(vauto.kind == Kind::VolumeSet && vauto.text == "AUTO");
    ControlRequest vset = parseControlRequest("VOLUME SET 37");
    assert(vset.kind == Kind::VolumeSet && vset.number == 40 && vset.text == "40");
    expectErr("VOLUME SET -5", "ERR volume value");
    expectErr("VOLUME SET 101", "ERR volume value");
    expectErr("VOLUME SET", "ERR volume syntax");
    expectErr("VOLUME FOO", "ERR volume syntax");

    // Display commands.
    assert(parseControlRequest("DISPLAY").kind == Kind::DisplayStatus);
    assert(parseControlRequest("DISPLAY STATUS").kind == Kind::DisplayStatus);
    assert(parseControlRequest("DISPLAY CLOCK").kind == Kind::DisplayClock);

    ControlRequest arm = parseControlRequest("DISPLAY ARMED 1730000020");
    assert(arm.kind == Kind::DisplayNumeric && arm.numeric == ControlRequest::Numeric::Armed);
    assert(arm.parameter == 1730000020);
    assert(parseControlRequest("DISPLAY BUSY 1730000000").numeric == ControlRequest::Numeric::Busy);
    assert(parseControlRequest("DISPLAY PLAY 1730000000").numeric == ControlRequest::Numeric::Play);
    expectErr("DISPLAY ARMED", "ERR display syntax");
    expectErr("DISPLAY ARMED abc", "ERR display syntax");
    expectErr("DISPLAY ARMED 12abc", "ERR display syntax");

    ControlRequest dv = parseControlRequest("DISPLAY VOLUME 2 90");
    assert(dv.kind == Kind::DisplayVolume && dv.number == 2 && dv.text == "90");
    expectErr("DISPLAY VOLUME 0 90", "ERR volume display");
    expectErr("DISPLAY VOLUME 61 90", "ERR volume display");
    expectErr("DISPLAY VOLUME abc 90", "ERR volume display");
    expectErr("DISPLAY VOLUME 2 12345", "ERR volume display");
    expectErr("DISPLAY VOLUME 2 W", "ERR unsupported glyph");

    ControlRequest dt = parseControlRequest("DISPLAY TEXT 5 HELLO");
    assert(dt.kind == Kind::DisplayText && dt.number == 5 && dt.text == "HELLO");
    ControlRequest dt2 = parseControlRequest("DISPLAY   TEXT   10   AuTo   42  ");
    assert(dt2.kind == Kind::DisplayText && dt2.text == "AuTo 42");
    expectErr("DISPLAY TEXT 0 HELLO", "ERR text arguments");
    expectErr("DISPLAY TEXT 61 HELLO", "ERR text arguments");
    std::string long65(65, 'A');
    expectErr("DISPLAY TEXT 5 " + long65, "ERR text arguments");
    expectErr("DISPLAY TEXT 5 HELLO!", "ERR unsupported glyph");
    expectErr("DISPLAY TEXT 5", "ERR display syntax");
    expectErr("DISPLAY RAW 3", "ERR display syntax");

    ControlRequest raw = parseControlRequest("DISPLAY RAW 3 0x77 0x1c 0x78 0x5c");
    assert(raw.kind == Kind::DisplayRaw && raw.number == 3);
    assert((raw.masks == std::array<uint8_t, 4>{0x77, 0x1c, 0x78, 0x5c}));
    ControlRequest raw_mask = parseControlRequest("DISPLAY RAW 3 0xff 1 2 3");
    assert(raw_mask.masks[0] == 0x7f);  // bit 7 masked off per protocol (& 0x7f)
    expectErr("DISPLAY RAW 0 1 2 3 4", "ERR raw timeout");
    expectErr("DISPLAY RAW 61 1 2 3 4", "ERR raw timeout");
    expectErr("DISPLAY RAW 3 zz 0 0 0", "ERR display syntax");
    expectErr("DISPLAY RAW 3 1 2 3", "ERR display syntax");
    expectErr("DISPLAY UNKNOWN 1", "ERR display syntax");

    // Music and voice arbitration commands.
    assert(parseControlRequest("MUSIC").kind == Kind::MusicStatus);
    assert(parseControlRequest("MUSIC STATUS").kind == Kind::MusicStatus);
    assert(parseControlRequest("MUSIC START").kind == Kind::MusicStart);
    assert(!parseControlRequest("MUSIC START").has_value);
    ControlRequest mst = parseControlRequest("MUSIC START 37");
    assert(mst.kind == Kind::MusicStart && mst.has_value && mst.number == 37);  // exact
    ControlRequest mset = parseControlRequest("MUSIC SET 37");
    assert(mset.kind == Kind::MusicSet && mset.number == 37);  // exact, not snapped
    assert(parseControlRequest("MUSIC STOP").kind == Kind::MusicStop);
    assert(parseControlRequest("MUSIC OFF").kind == Kind::MusicStop);
    assert(parseControlRequest("MUSIC UP").kind == Kind::MusicUp);
    assert(parseControlRequest("MUSIC DOWN").kind == Kind::MusicDown);
    expectErr("MUSIC SET -1", "ERR music volume value");
    expectErr("MUSIC SET 101", "ERR music volume value");
    expectErr("MUSIC START 101", "ERR music volume value");
    expectErr("MUSIC SET", "ERR music syntax");
    expectErr("MUSIC FOO", "ERR music syntax");

    assert(parseControlRequest("VOICE").kind == Kind::VoiceStatus);
    assert(parseControlRequest("VOICE STATUS").kind == Kind::VoiceStatus);
    assert(parseControlRequest("VOICE START").kind == Kind::VoiceStart);
    assert(parseControlRequest("VOICE BEGIN").kind == Kind::VoiceStart);
    assert(parseControlRequest("VOICE END").kind == Kind::VoiceEnd);
    ControlRequest ve = parseControlRequest("VOICE END 42");
    assert(ve.kind == Kind::VoiceEnd && ve.has_voice_gen && ve.voice_gen == 42);
    expectErr("VOICE END -1", "ERR voice gen");
    expectErr("VOICE END abc", "ERR voice gen");
    expectErr("VOICE FOO", "ERR voice syntax");

    std::cout << "ALL CONTROL PROTOCOL PARSER TESTS PASSED\n";
    return 0;
}
