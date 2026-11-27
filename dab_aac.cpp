/*
 * dab_aac - DAB+ receiver for the Bernstein app.
 *
 * Decoder path from dablin via the divinehawk/dab-radio fork: fire-code frame sync -> SuperframeFilter
 * (Reed-Solomon) -> FAAD2, PAD -> dynamic label (DL Plus) + MOT slideshow.
 *
 * Input: raw DAB+ sub-channel bytes. The app's tuner worker (radio.py, DABplay+ reference driver) pipes them in;
 * this program never touches the stick.
 * stdout: WAV stream, s16le stereo (mono is upmixed), sample rate of the service.
 * stderr: @DEC (decoder counters, every second), @DLS and @SLS records, plus a log.
 *   Everything broadcast-supplied goes through json_str(), so a radio text can never forge a record.
 *
 * Usage: dab_aac <bitrate_kbps> [-sls <dir>] [-msc <file>|-]
 *   -sls <dir>   save slideshow images there (slide-<n>.jpg/png) and announce them with @SLS
 *   -msc <file>  read a recorded sub-channel instead of stdin (offline test)
 */
#include <atomic>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <string>
#include <vector>
#ifdef _WIN32
#include <fcntl.h>
#include <io.h>
#endif

#include "dabplus_decoder.h"
#include "pad_decoder.h"
#include "subchannel_sink.h"
#include "tools.h"
#include <string>
#include <vector>

struct DecoderStats {
    uint64_t sf_ok{0}, sf_bad{0}, rs_corrections{0};
    bool frame_sync{false};
    std::string format;
};

static std::string json_str(const std::string& s) {
    std::string out = "\"";
    for(unsigned char c : s) {
        if(c == '"' || c == '\\') { out += '\\'; out += (char)c; }
        else if(c < 0x20 || c == 0x7F) { char b[8]; snprintf(b, sizeof b, "\\u%04x", c); out += b; }
        else out += (char)c;
    }
    return out + "\"";
}

static DecoderStats g_dec;
static std::atomic<bool> g_muted{false};

// --- PAD: radio text + slideshow --------------------------------------------------------------------
class PadReporter : public PADDecoderObserver {
public:
    explicit PadReporter(const std::string& dir) : m_dir(dir) {}

    void PADChangeDynamicLabel(const DL_STATE& dl) override {
        std::string text = CharsetTools::ConvertTextToUTF8(dl.raw.data(), dl.raw.size(), dl.charset, false, nullptr);
        std::string tags;
        for(const DL_PLUS_OBJECT& o : dl.dl_plus_objects) {
            if(o.content_type == 0) continue;
            if(!tags.empty()) tags += ",";
            tags += "{\"type\":" + json_str(DynamicLabelDecoder::ConvertDLPlusContentTypeToString(o.content_type)) +
                    ",\"text\":" + json_str(o.text) + "}";
        }
        fprintf(stderr, "@DLS {\"text\":%s,\"tags\":[%s],\"running\":%d}\n", json_str(text).c_str(), tags.c_str(),
                dl.dl_plus_ir ? 1 : 0);
        fflush(stderr);
    }

    void PADChangeSlide(const MOT_FILE& slide) override {
        if(m_dir.empty() || slide.content_type != MOT_FILE::CONTENT_TYPE_IMAGE) return;
        const char* ext = slide.content_sub_type == MOT_FILE::CONTENT_SUB_TYPE_JFIF ? "jpg"
                        : slide.content_sub_type == MOT_FILE::CONTENT_SUB_TYPE_PNG ? "png" : nullptr;
        if(!ext || slide.data.empty() || slide.data.size() > 1024 * 1024) return; // broadcast data: type + size cap
        // our own file name; the broadcast content_name is never used as a path
        std::string name = "slide-" + std::to_string(++m_count) + "." + ext;
        std::ofstream out(m_dir + "/" + name, std::ios::binary);
        if(!out.write(reinterpret_cast<const char*>(slide.data.data()), slide.data.size())) return;
        out.close();
        fprintf(stderr, "@SLS %s\n", name.c_str());
        fflush(stderr);
    }

private:
    std::string m_dir;
    unsigned m_count{0};
};

// --- audio sink: WAV on stdout ------------------------------------------------------------------------
static void put_le(std::vector<uint8_t>& b, uint32_t v, int n) { for(int i = 0; i < n; i++) b.push_back((v >> (8 * i)) & 0xFF); }

class WavSink : public SubchannelSinkObserver {
public:
    explicit WavSink(PADDecoder* pad) : m_pad(pad) {}

    void StartAudio(int samplerate, int channels) override {
        fprintf(stderr, "[dab_aac] audio %d Hz, %d ch\n", samplerate, channels);
        m_channels = channels;
        if(m_rate == 0) {
            m_rate = samplerate;
            std::vector<uint8_t> h;                       // streaming header: sizes unknown
            h.insert(h.end(), {'R', 'I', 'F', 'F'}); put_le(h, 0xFFFFFFFF, 4);
            h.insert(h.end(), {'W', 'A', 'V', 'E', 'f', 'm', 't', ' '}); put_le(h, 16, 4);
            put_le(h, 1, 2); put_le(h, 2, 2); put_le(h, samplerate, 4); put_le(h, samplerate * 4, 4);
            put_le(h, 4, 2); put_le(h, 16, 2);
            h.insert(h.end(), {'d', 'a', 't', 'a'}); put_le(h, 0xFFFFFFFF, 4);
            fwrite(h.data(), 1, h.size(), stdout);
        } else if(samplerate != m_rate) {
            // ponytail: a WAV stream can't change rate; the app restarts playback. Rare (service reconfiguration).
            fprintf(stderr, "[dab_aac] sample rate changed %d -> %d, stopping\n", m_rate, samplerate);
            exit(3);
        }
    }

    void PutAudio(const uint8_t* data, size_t len) override {
        if(g_muted || m_rate == 0) return;
        if(m_channels == 1) {                               // upmix so the WAV header stays valid
            m_stereo.resize(len * 2);
            for(size_t i = 0; i + 1 < len; i += 2) {
                memcpy(&m_stereo[i * 2], data + i, 2);
                memcpy(&m_stereo[i * 2 + 2], data + i, 2);
            }
            fwrite(m_stereo.data(), 1, m_stereo.size(), stdout);
        } else {
            fwrite(data, 1, len, stdout);
        }
        fflush(stdout);
    }

    void FormatChange(const AUDIO_SERVICE_FORMAT& fmt) override {
        g_dec.format = fmt.GetSummary();
        fprintf(stderr, "[dab_aac] format: %s\n", g_dec.format.c_str());
    }
    void AudioError(const std::string& hint) override { fprintf(stderr, "[dab_aac] audio error: %s\n", hint.c_str()); }
    void AudioWarning(const std::string& hint) override { fprintf(stderr, "[dab_aac] audio warning: %s\n", hint.c_str()); }

    void FECInfo(int corrections, bool uncorrectable) override {
        g_dec.rs_corrections += corrections;
        if(uncorrectable) { g_dec.sf_bad++; m_failures++; } else { g_dec.sf_ok++; m_failures = 0; }
    }

    void ProcessPAD(const uint8_t* xpad, size_t xpad_len, bool exact_len, const uint8_t* fpad) override {
        if(m_pad) m_pad->Process(xpad, xpad_len, exact_len, fpad);
    }

    int consecutive_failures() const { return m_failures; }
    void reset_failures() { m_failures = 0; }

private:
    PADDecoder* m_pad;
    int m_rate{0}, m_channels{2}, m_failures{0};
    std::vector<uint8_t> m_stereo;
};

// --- fire code (ETSI TS 102 563): finds the start of a DAB+ superframe in the MSC byte stream --------
static uint16_t FIRECODE_TABLE[256];

static void init_firecode_table() {
    for(int i = 0; i < 256; i++) {
        uint16_t crc = (uint16_t)(i << 8);
        for(int j = 0; j < 8; j++) crc = (crc & 0x8000) ? ((crc << 1) ^ 0x782F) : (crc << 1);
        FIRECODE_TABLE[i] = crc;
    }
}

static bool check_firecode(const uint8_t* frame) {
    if(frame[0] == 0 && frame[1] == 0) return false;
    uint16_t state = ((uint16_t)frame[2] << 8) | frame[3], sec;
    for(int i = 4; i < 11; i++) {
        sec = FIRECODE_TABLE[state >> 8];
        state = (uint16_t)(((sec & 0x00FF) ^ frame[i]) | ((sec ^ (state << 8)) & 0xFF00));
    }
    for(int i = 0; i < 2; i++) {
        sec = FIRECODE_TABLE[state >> 8];
        state = (uint16_t)(((sec & 0x00FF) ^ frame[i]) | ((sec ^ (state << 8)) & 0xFF00));
    }
    return state == 0;
}

// --- MSC bytes -> superframes, re-syncing after repeated RS failures ---------------------------------
class MscToSuperframe {
public:
    MscToSuperframe(int bitrate_kbps, SuperframeFilter* filter, WavSink* sink)
        : m_frame_size(bitrate_kbps * 3), m_filter(filter), m_sink(sink) {}

    void mscData(const std::vector<uint8_t>& data) {
        m_buf.insert(m_buf.end(), data.begin(), data.end());
        const size_t max_buf = (size_t)m_frame_size * 50;
        if(m_buf.size() > max_buf) m_buf.erase(m_buf.begin(), m_buf.begin() + (m_buf.size() - max_buf));

        if(g_dec.frame_sync && m_sink->consecutive_failures() >= 5) {
            fprintf(stderr, "[dab_aac] frame sync lost, searching\n");
            g_dec.frame_sync = false;
            g_muted = true;
            m_sink->reset_failures();
        }
        while(!g_dec.frame_sync && (int)m_buf.size() >= m_frame_size) {
            if(check_firecode(m_buf.data())) {
                g_dec.frame_sync = true;
                g_muted = false;
                fprintf(stderr, "[dab_aac] frame sync\n");
                break;
            }
            m_buf.erase(m_buf.begin());
        }
        while(g_dec.frame_sync && (int)m_buf.size() >= m_frame_size) {
            m_filter->Feed(m_buf.data(), m_frame_size);
            m_buf.erase(m_buf.begin(), m_buf.begin() + m_frame_size);
        }
    }

private:
    int m_frame_size;
    SuperframeFilter* m_filter;
    WavSink* m_sink;
    std::vector<uint8_t> m_buf;
};

static void report_decoder() {
    fprintf(stderr, "@DEC {\"sf_ok\":%llu,\"sf_bad\":%llu,\"rs\":%llu,\"sync\":%d,\"fmt\":%s}\n",
            (unsigned long long)g_dec.sf_ok, (unsigned long long)g_dec.sf_bad, (unsigned long long)g_dec.rs_corrections,
            g_dec.frame_sync, json_str(g_dec.format).c_str());
    fflush(stderr);
}

int main(int argc, char* argv[]) {
#ifdef _WIN32
    _setmode(_fileno(stdout), _O_BINARY); // else every 0x0A gets a 0x0D prepended
    _setmode(_fileno(stdin), _O_BINARY);
#endif
    if(argc < 2) {
        fprintf(stderr, "Usage: dab_aac <bitrate_kbps> [-sls <dir>] [-msc <file>|-]\n"
                        "Decodes raw DAB+ sub-channel bytes (from the tuner worker on stdin, or a recorded file).\n");
        return EXIT_FAILURE;
    }
    std::string sls_dir, msc_file = "-";
    for(int i = 2; i < argc; i++) {
        if(!strcmp(argv[i], "-sls") && i + 1 < argc) sls_dir = argv[++i];
        else if(!strcmp(argv[i], "-msc") && i + 1 < argc) msc_file = argv[++i];
        else { fprintf(stderr, "Unknown option: %s\n", argv[i]); return EXIT_FAILURE; }
    }

    init_firecode_table();
    PadReporter pad_reporter(sls_dir);
    PADDecoder pad(&pad_reporter, false);
    pad.SetMOTAppType(12); // X-PAD application type of MOT slideshow; FIG 0/13 isn't evaluated here
    WavSink sink(&pad);
    SuperframeFilter filter(&sink, true);
    MscToSuperframe msc(atoi(argv[1]), &filter, &sink);

    FILE* f = msc_file == "-" ? stdin : fopen(msc_file.c_str(), "rb");
    if(!f) { perror("msc file"); return EXIT_FAILURE; }
    int fd = fileno(f);
    std::vector<uint8_t> chunk(4096);
    auto last = std::chrono::steady_clock::now();
    for(;;) {
        // read() returns what the pipe has; fread() would wait for a full chunk and add latency
        int n = read(fd, chunk.data(), (unsigned)chunk.size());
        if(n <= 0) break;
        msc.mscData(std::vector<uint8_t>(chunk.begin(), chunk.begin() + n));
        auto now = std::chrono::steady_clock::now();
        if(now - last >= std::chrono::seconds(1)) { last = now; report_decoder(); }
    }
    report_decoder();
    return EXIT_SUCCESS;
}
