// One-line records on stderr for the Bernstein app (dab_radio.pyw parses them):
//   @STAT {json}   reception figures, about once per second
//   @DLS {json}    radio text (dab_aac only)
//   @SLS <file>    slideshow image written into the -sls directory (dab_aac only)
// Everything broadcast-supplied goes through json_str(), so a radio text can never forge a record.
#pragma once
#include <chrono>
#include <cstdio>
#include <string>
#include "raon_tuner.h"
#include "fic_decoder.h"

static std::string json_str(const std::string& s) {
    std::string out = "\"";
    for(unsigned char c : s) {
        if(c == '"' || c == '\\') { out += '\\'; out += (char)c; }
        else if(c < 0x20 || c == 0x7F) { char b[8]; snprintf(b, sizeof b, "\\u%04x", c); out += b; }
        else out += (char)c;
    }
    return out + "\"";
}

// Counts FIC FIBs; FICDecoder checks the CRC of every 32-byte FIB and reports the bad ones.
class FicCrcCounter : public FicObserver, public FICDecoderObserver {
public:
    uint64_t total{0}, bad{0};
    FicCrcCounter() : m_decoder(this, false) {}
    void ficData(uint8_t* data, int len) override {
        if(len <= 0) return;
        total += len / 32;
        m_decoder.Process(data, len);
    }
    void FICDiscardedFIB() override { bad++; }
private:
    FICDecoder m_decoder;
};

// Decoder-side counters; dab_aac fills them, dab_mp2 leaves them at zero.
struct DecoderStats {
    uint64_t sf_ok{0}, sf_bad{0}, rs_corrections{0};
    bool frame_sync{false};
    std::string format;
};

class StatReporter {
public:
    explicit StatReporter(RaonTunerInput& tuner, FicCrcCounter& fic) : m_tuner(tuner), m_fic(fic) {
        m_tuner.setFicObserver(&m_fic);
    }
    // call once per loop iteration: a signal polling step every 250 ms (a full round per second, so the
    // register traffic stays small next to the MSC reads), one record per second
    void tick(const DecoderStats& dec) {
        auto now = std::chrono::steady_clock::now();
        if(now - m_lastPoll >= std::chrono::milliseconds(250)) { m_lastPoll = now; m_tuner.pollSignal(); }
        if(now - m_last < std::chrono::seconds(1)) return;
        m_last = now;
        const SignalStats& s = m_tuner.signal();
        char raw[24];
        snprintf(raw, sizeof raw, "%02x/%02x/%02x/%02x", s.raw37, s.rawFB, s.rawCF, s.rawRf15);
        fprintf(stderr,
            "@STAT {\"ofdm\":%d,\"fec\":%d,\"clk\":%d,\"pll\":%d,\"rssi\":%.1f,\"snr\":%.1f,\"cer\":%u,\"ber\":%u,\"ovr\":%u,"
            "\"fib_ok\":%llu,\"fib_bad\":%llu,\"sf_ok\":%llu,\"sf_bad\":%llu,\"rs\":%llu,\"sync\":%d,"
            "\"fmt\":%s,\"raw\":\"%s\"}\n",
            s.ofdmLock, s.fecLock, s.clockLock, s.pllLock, s.rssiDbm, s.snrDb, s.cer, s.ber, s.mscOverruns,
            (unsigned long long)(m_fic.total - m_fic.bad), (unsigned long long)m_fic.bad,
            (unsigned long long)dec.sf_ok, (unsigned long long)dec.sf_bad, (unsigned long long)dec.rs_corrections,
            dec.frame_sync, json_str(dec.format).c_str(), raw);
        fflush(stderr);
    }
private:
    RaonTunerInput& m_tuner;
    FicCrcCounter& m_fic;
    std::chrono::steady_clock::time_point m_last{}, m_lastPoll{};
};
