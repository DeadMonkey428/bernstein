# Worker test without reception: the real radio.Radio against a scripted stick (same methods radio.Stick offers).
# Covers what a real lock would run: scan -> stations.json, play -> sink, the chip fallback, the zero-FIB retune,
# a decoder that goes away, a station switch, stop, and a driver error during connect.
# run: python tools/stick_test.py
import json, os, sys, tempfile, threading, time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import radio  # noqa: E402
from fic import crc16_ccitt  # noqa: E402  (radio put dabplayplus/ on sys.path)


def fib(fig):
    body = bytes(fig) + b"\xff" * (30 - len(fig))
    crc = crc16_ccitt(body) ^ 0xFFFF
    return body + bytes([crc >> 8, crc & 0xFF])


def label(s):
    return s.encode("ascii").ljust(16)[:16] + b"\xff\x00"


def fig1(ext, ident, text):          # FIG 1/0 ensemble or 1/1 service label, EBU Latin
    body = bytes([ext]) + ident.to_bytes(2, "big") + label(text)
    return bytes([1 << 5 | len(body)]) + body


def fig0_1(subch, bitrate):          # sub-channel, long form EEP 3-A (6 CU per 8 kbit/s)
    size = bitrate // 8 * 6
    body = bytes([0x01, subch << 2, 0, 0x80 | 0 << 4 | 2 << 2 | size >> 8, size & 0xFF])
    return bytes([0 << 5 | len(body)]) + body


def fig0_2(sid, subch):              # service with one primary DAB+ stream component
    body = bytes([0x02]) + sid.to_bytes(2, "big") + bytes([1, 63, subch << 2 | 2])
    return bytes([0 << 5 | len(body)]) + body


MUX = [fib(fig1(0, 0x4FFF, "TEST MUX")), fib(fig1(1, 0x4D01, "Alpha")), fib(fig1(1, 0x4D02, "Beta")),
       fib(fig0_1(3, 96)), fib(fig0_1(4, 64)), fib(fig0_2(0x4D01, 3)), fib(fig0_2(0x4D02, 4))]
BLOCK = b"".join(MUX[i % len(MUX)] for i in range(12))
BAD_BLOCK = bytes(len(BLOCK))        # all-zero FIBs: CRC fails


class FakeStick:
    script = {}                      # set per test

    def __init__(self, mfr):
        self.fw, self.plan, self.chip_audio, self.subch, self.mcu_signal = 4, 0, False, None, None
        self.calls, self.tunes, self.bad_fic_left = [], 0, self.script.get("bad_fic_reads", 0)
        FakeStick.last = self

    def drain_stale(self): return 0
    def version(self): return 4
    def power_on(self): pass
    def load_tables(self, p): pass

    def system_init(self):
        if self.script.get("init_error"):
            self.script["init_error"] -= 1
            raise ValueError("No backend available")

    def close(self): self.calls.append("close")

    def tune(self, khz, sync_timeout=1.5):
        self.tunes += 1
        time.sleep(0.02)
        if khz in self.script.get("locked", ()):
            return 0, {"sync": 3, "mode_bits": 0, "u1": 18133, "q": 4, "u15": 40, "loopB_rounds": 27}
        return -4, {"sync": 3, "mode_bits": 0, "u1": 1500, "why": "A: u1 1500 < 6500"}

    def fic_enable(self): pass

    def fic_read(self):
        time.sleep(0.024)            # the chip has a new FIC block every 24 ms
        if self.bad_fic_left:
            self.bad_fic_left -= 1
            return BAD_BLOCK
        return BLOCK

    def start_audio(self, subch, n): self.subch = subch; self.calls.append(("start", subch, n))
    def stop_audio(self): self.subch = None; self.calls.append("stop")

    def use_chip_audio(self): self.chip_audio = True; self.calls.append("chip")

    def msc_read(self, maxlen=4096):
        time.sleep(0.01)
        if self.script.get("silent_mcu") and not self.chip_audio:
            return b"", b"\xc2\x00\x00\x00\x00\x00"
        return b"\x55" * 288, b"\xc2\x00\x20\x01\x96\x00"

    def signal(self): return 150

    def page(self, p): self.cur_page = p

    def rreg(self, reg, n=1):        # page 4 regs 0x39/0x38: u1 = 0x076C = 1900
        return bytes([{0x39: 0x07, 0x38: 0x6C}.get(reg, 0)])


def wait(cond, secs=8.0):
    end = time.time() + secs
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def main():
    radio.Stick = FakeStick
    radio.find_stick = lambda: (object(), "wshtyr@126.com")
    radio.usb.util.dispose_resources = lambda dev: None
    radio.dtr100.read_service_list.__defaults__  # the real reference function reads through FakeStick.fic_read
    tmp = tempfile.mkdtemp()
    path = os.path.join(tmp, "stations.json")
    KHZ = radio.KHZ["12C"]

    # 1) a driver error during connect must not kill the worker
    FakeStick.script = {"init_error": 1, "locked": {KHZ}}
    r = radio.Radio(path)
    assert wait(lambda: r.state()["error"] and "ValueError" in r.state()["error"] or "No backend" in (r.state()["error"] or "")), r.state()
    assert wait(lambda: r.state()["connected"]), r.state()
    print("1 connect error survived, reconnected")

    # 2) scan: the reference read_service_list on our FIBs -> stations.json
    r.scan()
    assert wait(lambda: r.state()["scan"] and not r.state()["scan"]["running"], 20), r.state()["scan"]
    sts = json.load(open(path, encoding="utf-8"))
    assert [(s["name"], s["sub"], s["bitrate"], s["channel"], s["ensemble"]) for s in sts] == \
        [("Alpha", 3, 96, "12C", "TEST MUX"), ("Beta", 4, 64, "12C", "TEST MUX")], sts
    print("2 scan wrote", len(sts), "stations")

    # 3) play on the MCU path: bytes reach the sink, stop flushes
    got = []
    r.play(sts[0], got.append, token=1)
    assert wait(lambda: sum(map(len, got)) > 2000), r.state()["play"]
    p = r.state()["play"]
    assert p["token"] == 1 and p["phase"] == "audio" and p["tune"]["lock"] and p["tune"]["snr"] == 19.61, p
    assert ("start", 3, 288) in FakeStick.last.calls and not FakeStick.last.chip_audio
    r.stop()
    assert wait(lambda: not r.state()["play"]["running"]) and "stop" in FakeStick.last.calls
    print("3 play/stop on the MCU path ok, SNR at lock", p["tune"]["snr"], "dB")

    # 4) switch: B starts while A plays; A must end first, B must get the bytes
    got_a, got_b = [], []
    r.play(sts[0], got_a.append, token=2)
    assert wait(lambda: len(got_a) > 3)
    r.play(sts[1], got_b.append, token=3)
    assert wait(lambda: len(got_b) > 3 and r.state()["play"]["token"] == 3), r.state()["play"]
    n_a = len(got_a); time.sleep(0.3)
    assert len(got_a) == n_a, "A still receives after the switch"
    print("4 switch ok")

    # 5) the decoder goes away (Windows: OSError EINVAL): playback ends, the stick stays connected
    def broken(_):
        raise OSError(22, "Invalid argument")
    r.play(sts[0], broken, token=4)
    assert wait(lambda: r.state()["play"]["token"] == 4 and not r.state()["play"]["running"])
    assert r.state()["connected"] and r.state()["error"] is None, r.state()
    print("5 decoder gone: playback ended, stick still connected")

    # 6) lock without one valid FIB: retune (findings 2026-09-25)
    FakeStick.last.bad_fic_left = 70    # ~1.7 s: the first 1.5 s FIC window after the lock is all bad
    t0 = FakeStick.last.tunes
    r.play(sts[0], lambda b: None, token=5)
    assert wait(lambda: r.state()["play"]["token"] == 5 and r.state()["play"]["phase"] == "audio", 10), r.state()["play"]
    assert FakeStick.last.tunes - t0 >= 2, FakeStick.last.tunes - t0
    r.stop(); wait(lambda: not r.state()["play"]["running"])
    print("6 zero-FIB lock retuned:", FakeStick.last.tunes - t0, "tunes")

    # 7) silent MCU: after 2 s without a byte the chip path takes over, and stays chosen after a reconnect
    FakeStick.script = {"locked": {KHZ}, "silent_mcu": True}
    r._drop("test reconnect")
    got = []
    r.play(sts[0], got.append, token=6)
    assert wait(lambda: sum(map(len, got)) > 1000, 10), r.state()
    assert FakeStick.last.chip_audio and r.chip_audio_needed and r.state()["path"] == "Chip"
    r.stop(); wait(lambda: not r.state()["play"]["running"])
    r._drop("test reconnect 2")
    r.play(sts[0], lambda b: None, token=7)
    assert wait(lambda: r.state()["play"]["token"] == 7 and r.state()["play"]["phase"] == "audio")
    assert FakeStick.last.calls.index("chip") < FakeStick.last.calls.index(("start", 3, 288)), FakeStick.last.calls
    print("7 chip fallback after 2 s, chosen right away after a reconnect")

    # 8) no lock: a clear error, the station isn't played
    r.play(dict(sts[0], freq=radio.KHZ["5A"] * 1000, channel="5A"), lambda b: None, token=8)
    assert wait(lambda: r.state()["play"]["token"] == 8 and not r.state()["play"]["running"])
    assert r.state()["play"]["error"] == "Kein Empfang auf 5A: Signal zu schwach (u1 1500, nötig 6500)", r.state()["play"]
    print("8 no lock:", r.state()["play"]["error"])

    # 9) idle level monitor: one tune on the chosen channel, then u1 from register reads
    r.monitor("7A")
    assert wait(lambda: (r.state()["level"] or {}).get("channel") == "7A" and r.state()["level"]["u1"] == 1900, 5), r.state()["level"]
    assert r.state()["level"]["threshold"] == 6500 and len(r.state()["level"]["history"]) >= 2
    print("9 idle monitor on 7A: u1", r.state()["level"]["u1"])

    r.shutdown()
    assert not r.thread.is_alive() and "close" in FakeStick.last.calls
    print("10 shutdown joined the worker and closed the stick")
    print("stick test ok")


if __name__ == "__main__":
    main()
