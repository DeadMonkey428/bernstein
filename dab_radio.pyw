"""Bernstein (DAB+ radio): one window for scan, presets, playback and reception diagnosis.

Stick: radio.py (DABplay+ reference driver in one worker thread) tunes and reads the raw sub-channel.
Audio: worker -> dab_aac.exe (DAB+ decoder, stdin) -> ffmpeg (to mp3) -> HTTP -> <audio> in the window.
       MP2 services skip dab_aac: the worker feeds ffmpeg directly.
All child processes run with CREATE_NO_WINDOW; closing the window stops them.
"""
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
FROZEN = getattr(sys, "frozen", False)
BIN = getattr(sys, "_MEIPASS", HERE)  # bundled files: ui.html, fonts, dab_aac.exe, ffmpeg.exe, libusb, dabplayplus/
# the station list must live somewhere writable; the packed exe may sit in Program Files or a temp dir
DATA = os.environ.get("DAB_DATA") or (  # ponytail: env override only for tests/screenshots
    os.path.join(os.environ.get("LOCALAPPDATA", HERE), "Bernstein") if FROZEN else HERE)
_OLD = os.path.join(os.environ.get("LOCALAPPDATA", HERE), "DAB Radio")  # the app's name before 2026-11-27
if FROZEN and not os.environ.get("DAB_DATA") and os.path.isdir(_OLD) and not os.path.exists(DATA):
    os.rename(_OLD, DATA)  # keeps the station list and settings
os.makedirs(DATA, exist_ok=True)
STATIONS = os.path.join(DATA, "stations.json")
# presets/volume/last station; the webview runs in private mode on a random port, so localStorage would not persist
PREFS = os.path.join(DATA, "prefs.json")
SLIDES = os.path.join(DATA, "slides")  # <freq>-<sub>.jpg|png: last image per station
LIVE = os.path.join(SLIDES, "live")    # dab_aac writes the running station's slides here
os.makedirs(SLIDES, exist_ok=True)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
FFMPEG = os.path.join(BIN, "ffmpeg.exe")  # slim build: wav/mp2 in, mp3 out (build.sh)
DAB_AAC = os.path.join(BIN, "dab_aac.exe")

SLIDE_NAME = re.compile(r"^slide-\d{1,9}\.(jpg|png)$")  # the only names dab_aac writes
SLIDE_URL = re.compile(r"^/slides/(live/slide-\d{1,9}\.(?:jpg|png)|\d{9}-\d{1,2}\.(?:jpg|png))$")


def stations():
    try:
        with open(STATIONS, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def parse_record(line):
    """One stderr line of dab_aac -> (kind, value) or None (see app_report.h / dab_aac.cpp)."""
    line = line.strip()
    try:
        if line.startswith("@DEC "):
            return "dec", json.loads(line[5:])
        if line.startswith("@DLS "):
            return "dls", json.loads(line[5:])
    except ValueError:
        return None
    if line.startswith("@SLS "):
        name = line[5:]
        return ("sls", name) if SLIDE_NAME.match(name) else None
    return None


def spawn(args, **kw):
    return subprocess.Popen(args, cwd=DATA, creationflags=NO_WINDOW, **kw)


def logo_path(st):
    """Last slideshow image of a station (its logo, a cover or a news card: the broadcast doesn't say), if any."""
    for ext in ("jpg", "png"):
        p = os.path.join(SLIDES, f"{st['freq']}-{st['sub']}.{ext}")
        if os.path.exists(p):
            return p
    return None


def kill(procs):
    for p in procs:
        if p and p.poll() is None:
            p.kill()


_tokens = itertools.count(1)


class Session:
    """One playing station: radio worker -> [dab_aac] -> ffmpeg, plus dab_aac's @DEC/@DLS/@SLS records."""

    def __init__(self, index, st):
        self.index, self.st, self.bytes, self.started = index, st, 0, time.time()
        self.token = next(_tokens)
        self.dec_stats, self.dls, self.slide = None, None, None
        shutil.rmtree(LIVE, ignore_errors=True)
        os.makedirs(LIVE, exist_ok=True)
        aac = st["codec"] == "aac"
        self.ff = spawn([FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "wav" if aac else "mp3", "-i", "pipe:0",
                         "-vn", "-c:a", "libmp3lame", "-b:a", "256k", "-f", "mp3", "pipe:1"],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.dec = None
        if aac:
            self.dec = spawn([DAB_AAC, str(st["bitrate"]), "-sls", LIVE],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            threading.Thread(target=self.records, daemon=True).start()
            threading.Thread(target=self.pump, daemon=True).start()
        self.target = self.dec.stdin if aac else self.ff.stdin
        radio.play(st, self.sink, self.token)

    def sink(self, data):
        """Called by the radio worker with raw sub-channel bytes; OSError ends playback there."""
        self.target.write(data)
        self.target.flush()
        if not self.dec:
            self.bytes += len(data)

    def records(self):
        for raw in iter(self.dec.stderr.readline, b""):
            rec = parse_record(raw.decode("utf-8", "replace"))
            if not rec:
                continue
            kind, value = rec
            if kind == "dec":
                self.dec_stats = value
            elif kind == "dls":
                self.dls = value
            elif kind == "sls":
                self.new_slide(value)

    def new_slide(self, name):
        src = os.path.join(LIVE, name)
        try:
            if not 0 < os.path.getsize(src) <= 1024 * 1024:
                return
            ext = name.rsplit(".", 1)[1]
            for old in ("jpg", "png"):  # one cached image per station
                try:
                    os.remove(os.path.join(SLIDES, f"{self.st['freq']}-{self.st['sub']}.{old}"))
                except OSError:
                    pass
            shutil.copy(src, os.path.join(SLIDES, f"{self.st['freq']}-{self.st['sub']}.{ext}"))
        except OSError:
            return
        if self.slide:  # keep the live dir small: only the current slide stays
            try:
                os.remove(os.path.join(LIVE, self.slide.rsplit("/", 1)[1]))
            except OSError:
                pass
        self.slide = f"/slides/live/{name}"

    def pump(self):
        try:
            while data := self.dec.stdout.read1(65536):
                self.bytes += len(data)
                self.ff.stdin.write(data)
                self.ff.stdin.flush()
        except OSError:
            pass
        finally:
            try:
                self.ff.stdin.close()
            except OSError:
                pass

    def alive(self):
        return self.ff.poll() is None and (self.dec is None or self.dec.poll() is None)

    def stop(self):
        radio.stop()
        kill([self.dec, self.ff])


class Player:
    def __init__(self):
        self.lock, self.cur, self.last_error, self.restart = threading.Lock(), None, None, False

    def start(self, index, st):
        with self.lock:
            if self.cur:
                self.cur.stop()
            self.cur, self.last_error, self.restart = Session(index, st), None, False
            return self.cur

    def stop(self, only=None):
        with self.lock:
            if self.cur and (only is None or only is self.cur):
                # dab_aac exits with 3 when the service changes its sample rate: the window replays the station.
                self.restart = bool(self.cur.dec and self.cur.dec.poll() == 3)
                self.cur.stop()
                self.cur = None

    def state(self, rs):
        s = self.cur
        rp = rs.get("play") or {}
        mine = s is not None and rp.get("token") == s.token
        if s and mine and not rp.get("running"):  # the worker ended it: no lock, stick gone, decoder gone
            self.last_error = rp.get("error") or ("Wiedergabe beendet" if rp.get("phase") != "stopped" else None)
            self.stop(s)
            s = None
        elif s and not s.alive():
            self.stop(s)
            s = None
        if not s:
            return {"running": False, "index": None, "error": self.last_error, "restart": self.restart}
        return {"running": True, "index": s.index, "bytes": s.bytes, "secs": round(time.time() - s.started, 1),
                "error": rp.get("error") if mine else None, "phase": rp.get("phase") if mine else "tune",
                "tune": rp.get("tune") if mine else None, "signal": rp.get("signal") if mine else None,
                "bars": rp.get("bars", 0) if mine else 0, "fib_ok": rp.get("fib_ok", 0) if mine else 0,
                "fib_bad": rp.get("fib_bad", 0) if mine else 0, "history": rp.get("history", []) if mine else [],
                "dec": s.dec_stats, "dls": s.dls, "slide": s.slide}


player = Player()
radio = None  # radio.Radio, created in main() (imports pyusb/libusb)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):  # pythonw has no stderr
        pass

    def reply(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/":
            with open(os.path.join(BIN, "ui.html"), "rb") as f:
                return self.reply(200, f.read(), "text/html; charset=utf-8")
        if url.path == "/fonts/Archivo.ttf":  # bundled so the app needs no network
            with open(os.path.join(BIN, "fonts", "Archivo.ttf"), "rb") as f:
                return self.reply(200, f.read(), "font/ttf")
        if url.path == "/api/state":
            sts = stations()
            for st in sts:
                p = logo_path(st)
                st["logo"] = f"/slides/{os.path.basename(p)}?v={int(os.path.getmtime(p))}" if p else None
            rs = radio.state()
            scan = rs.get("scan") or {"running": False}
            return self.reply(200, {"stations": sts, "channels": radio_mod.CHANNELS, "scan": scan,
                                    "play": player.state(rs), "measure": rs.get("measure"), "level": rs.get("level"),
                                    "radio": {k: rs.get(k) for k in ("connected", "error", "fw", "manufacturer", "path", "job")},
                                    "ffmpeg": os.path.exists(FFMPEG)})
        if m := SLIDE_URL.match(url.path):  # broadcast images: fixed name pattern only, never a free path
            p = os.path.join(SLIDES, *m[1].split("/"))
            try:
                if os.path.getsize(p) <= 1024 * 1024:
                    with open(p, "rb") as f:
                        return self.reply(200, f.read(), "image/png" if p.endswith(".png") else "image/jpeg")
            except OSError:
                pass
            return self.reply(404, {"error": "not found"})
        if url.path == "/stream":
            return self.stream(int(parse_qs(url.query).get("i", ["-1"])[0]))
        if url.path == "/api/prefs":
            try:
                with open(PREFS, encoding="utf-8") as f:
                    return self.reply(200, json.load(f))
            except (OSError, ValueError):
                return self.reply(200, {})
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        url = urlparse(self.path)
        path = url.path
        if path == "/api/prefs":
            n = int(self.headers.get("Content-Length") or 0)
            try:
                prefs = json.loads(self.rfile.read(n)) if 0 < n <= 65536 else None
            except ValueError:
                prefs = None
            if not isinstance(prefs, dict):
                return self.reply(400, {"error": "expected a JSON object"})
            with open(PREFS + ".tmp", "w", encoding="utf-8") as f:
                json.dump(prefs, f, ensure_ascii=False)
            os.replace(PREFS + ".tmp", PREFS)  # never leave a half-written file behind
        elif path == "/api/scan":
            player.stop()
            radio.scan()
        elif path == "/api/measure":
            ch = parse_qs(url.query).get("ch", [""])[0].upper()
            if ch not in radio_mod.KHZ:
                return self.reply(400, {"error": "unknown channel"})
            player.stop()
            radio.measure(ch)
        elif path == "/api/monitor":
            ch = parse_qs(url.query).get("ch", [""])[0].upper()
            if ch not in radio_mod.KHZ:
                return self.reply(400, {"error": "unknown channel"})
            radio.monitor(ch)
        elif path in ("/api/scan/stop", "/api/measure/stop"):
            radio.stop()
        elif path == "/api/stop":
            player.stop()
        else:
            return self.reply(404, {"error": "not found"})
        self.reply(200, {"ok": True})

    def stream(self, i):
        sts = stations()
        rs = radio.state()
        if (rs.get("scan") or {}).get("running") or not os.path.exists(FFMPEG) or not 0 <= i < len(sts):
            return self.reply(409, {"error": "busy"})
        s = player.start(i, sts[i])
        self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            while chunk := s.ff.stdout.read1(16384):
                self.wfile.write(chunk)
        except OSError:
            pass  # window closed the stream
        finally:
            player.stop(s)


def selftest():
    kind, dec = parse_record('@DEC {"sf_ok":12,"sf_bad":1,"rs":40,"sync":1,"fmt":"HE-AAC v2, 48 kHz Stereo"}\n')
    assert kind == "dec" and dec["sf_ok"] == 12 and dec["fmt"].startswith("HE-AAC"), dec
    kind, dl = parse_record('@DLS {"text":"Now: \\"X\\"\\u000a","tags":[{"type":"ITEM.ARTIST","text":"A"}],"running":1}')
    assert kind == "dls" and dl["text"] == 'Now: "X"\n' and dl["tags"][0]["type"] == "ITEM.ARTIST", dl
    assert parse_record("@SLS slide-3.jpg") == ("sls", "slide-3.jpg")
    assert parse_record("@SLS ../../evil.jpg") is None and parse_record("@SLS slide-1.exe") is None
    assert parse_record("@DEC {broken") is None and parse_record("[dab_aac] frame sync") is None
    assert SLIDE_URL.match("/slides/live/slide-12.png") and SLIDE_URL.match("/slides/223936000-3.jpg")
    assert not SLIDE_URL.match("/slides/../prefs.json") and not SLIDE_URL.match("/slides/live/../../x.jpg")
    radio_mod.selftest()
    print("selftest ok")


def main():
    global radio
    if "--test" in sys.argv:  # DAB_TEST_OUT: the windowed exe has no console, so the result goes to a file
        out = os.environ.get("DAB_TEST_OUT")
        try:
            selftest()
            result = "selftest ok"
        except Exception:
            import traceback
            result = traceback.format_exc()
        if out:
            with open(out, "w", encoding="utf-8") as f:
                f.write(result)
        sys.exit(0 if result == "selftest ok" else 1)
    radio = radio_mod.Radio(STATIONS)
    ThreadingHTTPServer.daemon_threads = True
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    try:
        if "--serve" in sys.argv:  # browser/debug mode without the native window
            print(url, flush=True)
            threading.Event().wait()
        else:
            import webview
            webview.create_window("Bernstein", url, width=1180, height=740, min_size=(940, 640),
                                  background_color="#C9CDD1")
            webview.start()
    finally:
        player.stop()
        if radio:
            radio.shutdown()  # waits for stop_audio (MCU flush) and releases the stick


sys.path.insert(0, BIN)
import radio as radio_mod  # noqa: E402

if __name__ == "__main__":
    main()
