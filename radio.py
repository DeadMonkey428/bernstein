"""Tuner worker of the Bernstein app: drives the C100 / DTR-100 dongle family (USB 16c0:05dc).

The chip is driven only by the DABplay+ reference driver (dabplayplus/dtr100.py, fic.py, pad.py: unchanged copies,
MIT, github.com/jvspier/dabplayplus). This module adds just what that project's maintained Kotlin driver (Dtr100.kt)
added later, line for line:
  - the interface check up to 100 times 5 ms apart (issue #3: a "wshtyr@126.com" stick, the same make as ours),
  - a clock plan that doesn't apply is a failed tune, not a dead stick,
  - the chip-audio fallback for firmware-4 sticks whose MCU passes no audio (2 s without a byte),
  - the signal value (CER) and its bars.
Every transfer the stick sees comes from dtr100.py or one of these documented fixes; nothing else is sent.

One thread owns the stick. The app talks to it through Radio.scan/play/measure/stop and reads Radio.state().
"""
import collections
import json
import os
import queue
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
BIN = getattr(sys, "_MEIPASS", HERE)
sys.path.insert(0, os.path.join(BIN, "dabplayplus"))
# pyusb finds libusb through PATH; the bundled libusb-1.0.dll sits next to the app files
os.environ["PATH"] = BIN + os.pathsep + os.environ.get("PATH", "")
import usb.core  # noqa: E402
import usb.util  # noqa: E402
import dtr100  # noqa: E402
import fic  # noqa: E402

CHANNELS = fic.BAND3                       # [(name, kHz)], ETSI EN 300 401 raster
KHZ = dict(CHANNELS)
SIGNAL_NONE = 2000                         # Dtr100.kt: CER value meaning nothing receivable
# CNR raw value (page 6 regs 0x7E/0x7F, the tune's "u15") -> SNR in 1/1000 dB: Raontech MTV318 SDK g_awSNR_15_160
SNR_15_160 = (
    33163, 32214, 31327, 30496, 29714, 28978, 28281, 27622, 26995, 26400, 25832, 25290, 24772, 24277,
    23801, 23345, 22907, 22486, 22080, 21690, 21313, 20949, 20597, 20257, 19928, 19610, 19301, 19002,
    18712, 18430, 18156, 17890, 17632, 17380, 17135, 16897, 16665, 16438, 16218, 16002, 15792, 15587,
    15387, 15192, 15001, 14814, 14631, 14453, 14278, 14107, 13939, 13775, 13615, 13457, 13303, 13152,
    13004, 12858, 12715, 12575, 12438, 12303, 12171, 12041, 11913, 11788, 11664, 11543, 11424, 11307,
    11192, 11078, 10967, 10857, 10749, 10643, 10539, 10436, 10334, 10235, 10136, 10039, 9944, 9850,
    9757, 9666, 9576, 9487, 9400, 9314, 9229, 9145, 9062, 8980, 8900, 8820, 8742, 8664,
    8588, 8512, 8438, 8364, 8292, 8220, 8149, 8079, 8010, 7942, 7874, 7807, 7742, 7676,
    7612, 7548, 7485, 7423, 7362, 7301, 7241, 7181, 7123, 7064, 7007, 6950, 6894, 6838,
    6783, 6728, 6674, 6621, 6568, 6516, 6464, 6412, 6362, 6311, 6262, 6212, 6164, 6115,
    6067, 6020, 5973, 5927, 5881, 5835,
)


def snr_db(raw):
    """rtvTDMB_GetCNR's conversion of the raw CNR value; None when there is none."""
    if not raw:
        return None
    if raw < 15:
        return 33.0
    if raw <= 160:
        return SNR_15_160[raw - 15] / 1000
    return 5.44


def signal_bars(sig):
    """Dtr100.signalBars: bars from the CER (0 = perfect, SIGNAL_NONE = nothing); RAON's antenna-level steps."""
    if sig is None or sig >= SIGNAL_NONE:
        return 0
    return 1 if sig >= 700 else 2 if sig >= 400 else 3 if sig >= 180 else 4


def find_stick():
    """The first 16c0:05dc device shaped like a C100 (bulk 0x02 + 0x82, not low speed: Dtr100 1.2.1, issue #1);
    the id is shared with hobby devices such as USBasp. Returns (device, manufacturer) or (None, None)."""
    for dev in usb.core.find(find_all=True, idVendor=dtr100.VID, idProduct=dtr100.PID):
        try:
            eps = {ep.bEndpointAddress: usb.util.endpoint_type(ep.bmAttributes)
                   for ep in dev.get_active_configuration()[(0, 0)]}
        except usb.core.USBError:
            try:
                eps = {ep.bEndpointAddress: usb.util.endpoint_type(ep.bmAttributes) for ep in dev[0][(0, 0)]}
            except (usb.core.USBError, IndexError):
                continue
        bulk = usb.util.ENDPOINT_TYPE_BULK
        if eps.get(dtr100.EP_OUT) != bulk or eps.get(dtr100.EP_IN) != bulk or dev.speed == usb.util.SPEED_LOW:
            continue
        try:
            mfr = usb.util.get_string(dev, dev.iManufacturer)
        except (usb.core.USBError, ValueError):
            mfr = None
        return dev, mfr
    return None, None


class Stick(dtr100.DTR100):
    """dtr100.DTR100 plus the later fixes of Dtr100.kt (see the module docstring)."""
    INTERFACE_TRIES = 100
    CHIP_READ = 0x800                      # DABdream+'s threshold and read size when reading audio from the chip

    def __init__(self, manufacturer):
        dtr100.MFR = manufacturer          # DTR100 picks the device by this string; find_stick() chose it by shape
        super().__init__(verbose=False)
        self.manufacturer = manufacturer
        self.chip_audio = False
        self.mcu_signal = None
        self.interface_checks = 0

    def drain_stale(self, max_reads=64):   # Dtr100.drainStale: replies a killed session left queued; reads only
        total = 0
        for _ in range(max_reads):
            try:
                n = len(self.dev.read(dtr100.EP_IN, 16384, 30))
            except usb.core.USBError:
                break
            if n <= 0:
                break
            total += n
        return total

    def check_interface(self):             # Dtr100.awaitInterface
        for k in range(1, self.INTERFACE_TRIES + 1):
            if super().check_interface():
                self.interface_checks = k
                return True
            time.sleep(0.005)
        return False

    def tune(self, f, sync_timeout=1.5):
        try:
            return super().tune(f, sync_timeout)
        except RuntimeError as e:          # set_clock_plan: "clock plan not applied" is a failed tune (Dtr100: -14)
            if "clock plan" in str(e):
                return -14, {"why": "clock plan not applied"}
            raise

    def start_audio(self, subch, n):       # Dtr100.startAudio; the chip path keeps the MCU out of it
        if not self.chip_audio:
            return super().start_audio(subch, n)
        self.demod_restart_nowait()
        self.page(9); self.wlist([(0x56, 0x08), (0x57, 0x00)])
        self.page(9); self.wlist([(0x48, 0x00), (0x48, 0x05)])
        self.page(9); self.wreg(0x35, 0x70)
        self.page(7); self.irq_mask &= 0x8F; self.wreg(0x62, self.irq_mask)
        self.page(9); self.wreg(0x3A, 0x80 | subch)
        self.page(9); self.wreg(0x35, 0x7E)
        self.page(7); self.wreg(0x62, self.irq_mask)
        self.msc_size, self.subch = n, subch

    def use_chip_audio(self):              # Dtr100.useChipAudio
        if self.chip_audio:
            return
        self.chip_audio = True
        if self.subch is None:
            return
        if self.fw is not None and self.fw > 4:
            self._expect(self._xfer([0x43, 0, 0, 0], 4), 0xC3, "msc flag off")
        elif self.fw is not None and self.fw > 1:
            self._expect(self._xfer([0x41, 0, 0, 0], 4), 0xC1, "stop msc")
        self.page(9)
        self.wlist([(0x56, 0x08), (0x57, 0x00), (0x48, 0x00), (0x48, 0x05), (0x35, 0x04)])

    def msc_read(self, maxlen=4096):       # Dtr100.mscRead
        if not self.chip_audio:
            data, st = super().msc_read(maxlen)
            if len(st) >= 6 and st[0] == 0xC2:
                self.mcu_signal = st[4] | st[5] << 8
            return data, st
        self.page(9)
        st = self.rreg(0x33, 3)
        if not st[0] & 0x70:
            return b"", st
        if st[0] & 0x60:                   # overflow: reset the buffer
            self.wlist([(0x48, 0x00), (0x48, 0x05)])
            self.page(9); self.wreg(0x35, 0x04)
            return b"", st
        self.page(0x0C)
        data = self.rreg(0x10, self.CHIP_READ)
        self.page(9); self.wreg(0x35, 0x04)
        return data, st

    def chip_signal(self):                 # Dtr100.chipSignal (DABdream+'s RaonTunerInput::getAntennaLevel)
        self.page(9)
        if not self.rreg(0x37)[0] & 1:
            return SIGNAL_NONE
        tot = int.from_bytes(b"".join(self.rreg(r) for r in range(0x88, 0x8C)), "big")
        err = int.from_bytes(b"".join(self.rreg(r) for r in range(0x8C, 0x90)), "big")
        d7 = self.rreg(0xD7)[0]
        if tot == 0:
            cer = SIGNAL_NONE
        elif err <= 4000:
            cer = 0
        else:
            cer = err * 1000 // tot * 10
            cer = cer if cer < 1201 else SIGNAL_NONE
        if tot == 0 or not d7 & 0x10 or cer == SIGNAL_NONE:
            self.page(9); self.wlist([(0x46, 0x1E), (0x35, 0x01), (0x46, 0x16)])
        return cer

    def signal(self):
        return self.chip_signal() if self.chip_audio else self.mcu_signal


def stations_from_labels(labels, name, khz):
    """FIC labels of one ensemble (fic.parse_fib) -> station dicts for every audio service with a playable
    primary component (DAB+ needs the sub-channel bitrate for its frame size)."""
    out = []
    ens = labels.get("ensemble", "")
    for sid, label in sorted(labels.get("services", {}).items()):
        comps = labels.get("comps", {}).get(sid, [])
        comp = next((c for c in comps if c["primary"]), comps[0] if comps else None)
        if not comp or comp["ascty"] not in (0, 63):
            continue
        sc = labels.get("subch", {}).get(comp["subch"], {})
        if not sc.get("bitrate"):
            continue
        out.append({"name": label.strip() or f"{sid:04X}", "ensemble": ens.strip(), "freq": khz * 1000, "sub": comp["subch"],
                    "codec": "aac" if comp["ascty"] == 63 else "mp2", "bitrate": sc["bitrate"], "channel": name,
                    "sid": sid})
    return out


def why_text(t):
    """The vendor tune routine's rejection (info['why']) in words; t is Radio._tune_info()."""
    why = t.get("why") or ""
    if t.get("lock"):
        return "eingerastet, aber kein gültiger FIC"
    if why.startswith("A:") and t.get("u1") is not None:
        need = f", nötig {t['threshold']}" if t.get("threshold") else ""
        return f"Signal zu schwach (u1 {t['u1']}{need})"
    if why in ("no sync", "sync timeout"):
        return "kein DAB-Signal erkannt"
    if why == "pll" or why.startswith("clock plan"):
        return "Tuner-Synthese rastet nicht ein, Stick ab- und wieder anstecken"
    return f"Demodulator rastet nicht ein ({why or 'unbekannt'})"


def scan_tries_allowed(info):
    """tools/dtr100.py scan(): channels that reached sync 3 get a second try, promising ones (u1 >= 1000) three."""
    return 3 if (info.get("u1") or 0) >= 1000 else 2 if info.get("sync") == 3 else 1


class Radio:
    """The one thread that owns the stick. Commands are queued; long jobs (scan, play, measure) check for the next
    command between steps and stop when one arrives."""

    def __init__(self, stations_path):
        self.stations_path = stations_path
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.d = None
        self.delivered_once = False       # Dtr100Tuner: once the MCU path delivered audio on this connection, no fallback
        self.chip_audio_needed = False    # C100.chipAudioNeeded: after a reconnect, read from the chip straight away
        self.closing = False
        self.monitor_ch = None            # channel the idle level monitor should watch (the selected station's)
        self.tuned = None                 # (channel, threshold) of the last tune: the chip keeps measuring u1 there
        self.level_hist = collections.deque(maxlen=120)
        self.next_level = 0.0
        self._st = {"connected": False, "error": None, "fw": None, "manufacturer": None, "path": None,
                    "job": None, "scan": None, "play": None, "measure": None, "level": None}
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    # --- API (any thread) ----------------------------------------------------------------
    def scan(self):
        self.q.put(("scan",))

    def play(self, station, sink, token=None):
        """sink(bytes) gets the raw sub-channel data; it raises OSError when the consumer is gone. `token` is
        echoed in state()["play"] so the caller can tell its own playback from an earlier one."""
        self.q.put(("play", station, sink, token))

    def measure(self, channel):
        self.q.put(("measure", channel))

    def monitor(self, channel):
        """Antenna level for this channel while nothing else runs (one tune, then register reads only)."""
        if channel in KHZ:
            self.monitor_ch = channel

    def stop(self):
        self.q.put(("stop",))

    def shutdown(self, timeout=5.0):
        """Stop what runs (stop_audio flushes the MCU), release the stick, end the thread."""
        self.closing = True
        self.q.put(("stop",))
        self.thread.join(timeout)

    def state(self):
        with self.lock:
            return json.loads(json.dumps(self._st))  # deep copy, JSON-safe

    def _set(self, **kw):
        with self.lock:
            self._st.update(kw)

    def _upd(self, key, **kw):
        with self.lock:
            if self._st.get(key) is not None:
                self._st[key].update(kw)

    # --- worker ---------------------------------------------------------------------------
    def _run(self):
        while not self.closing:
            try:
                self._step()
            except Exception as e:         # never let the worker die: drop the stick and reconnect on the next round
                self._drop(f"Fehler im Tuner-Treiber: {type(e).__name__}: {e}")
                time.sleep(1.0)
        if self.d is not None:
            try:
                self.d.close()
            except Exception:
                pass

    def _step(self):
        try:
            cmd = self.q.get(timeout=0.25 if self.d is not None else 2.0)
        except queue.Empty:
            cmd = None
        if self.closing:
            return
        if cmd is None and self.d is not None:
            return self._monitor_tick()
        if not self._connect():
            if cmd and cmd[0] == "play":
                self._set(play={"running": False, "error": self._st["error"], "station": cmd[1], "token": cmd[3]})
            return
        if cmd is None or cmd[0] == "stop":
            return
        try:
            self._set(job=cmd[0])
            if cmd[0] == "scan":
                self._scan()
            elif cmd[0] == "play":
                self._play(cmd[1], cmd[2], cmd[3])
            elif cmd[0] == "measure":
                self._measure(cmd[1])
        except (usb.core.USBError, RuntimeError, OSError, ValueError, IndexError) as e:
            self._drop(f"Verbindung zum DAB-Stick verloren ({e})")
            if cmd[0] == "play":
                self._upd("play", running=False, error=self._st["error"])
        finally:
            self._set(job=None)

    def _connect(self):
        if self.d is not None:
            return True
        try:
            dev, mfr = find_stick()
            if dev is None:
                self._set(connected=False, error="DAB-Stick nicht gefunden. Ist er eingesteckt?")
                return False
            usb.util.dispose_resources(dev)
            d = Stick(mfr)
            d.drain_stale()
            d.version()
            d.power_on()
            d.load_tables(os.path.join(BIN, "dabplayplus", "tables.json"))
            d.system_init()
            if self.chip_audio_needed and d.fw > 1:
                d.use_chip_audio()
        except SystemExit:                 # DTR100.__init__ exits when it finds no device
            self._set(connected=False, error="DAB-Stick nicht gefunden. Ist er eingesteckt?")
            return False
        except (usb.core.USBError, RuntimeError, OSError, ValueError, IndexError) as e:
            self._set(connected=False, error=f"DAB-Stick antwortet nicht: {e}. Stick ab- und wieder anstecken.")
            try:
                d.close()
            except Exception:
                pass
            return False
        self.d = d
        self.delivered_once = False
        self.tuned = None
        self._set(connected=True, error=None, fw=d.fw, manufacturer=mfr, path="Chip" if d.chip_audio else "MCU")
        return True

    def _drop(self, msg):
        try:
            self.d.close()
        except Exception:
            pass
        self.d = None
        self._set(connected=False, error=msg)

    def _interrupted(self):
        return not self.q.empty()

    def _tuned_to(self, channel, ti):
        """Called after every tune: the chip goes on measuring u1 on this channel until the next tune."""
        if not self.tuned or self.tuned[0] != channel:
            self.level_hist.clear()
        self.tuned = (channel, ti.get("threshold") or (self.tuned[1] if self.tuned and self.tuned[0] == channel else None))
        if ti.get("u1"):
            self._publish_level(ti["u1"])

    def _publish_level(self, u1):
        self.level_hist.append(u1)
        ch, th = self.tuned
        self._set(level={"channel": ch, "u1": u1, "threshold": th, "history": list(self.level_hist), "t": time.time()})

    def _read_level(self):
        """u1 = page 4 regs 0x39 << 8 | 0x38, the vendor tune's signal metric. After a tune the chip re-measures it
        every 0.3-0.5 s (0 while a measurement runs), so reading it needs no new tune."""
        if not self.tuned or time.monotonic() < self.next_level:
            return
        self.next_level = time.monotonic() + 0.25
        self.d.page(4)
        u1 = self.d.rreg(0x39)[0] << 8 | self.d.rreg(0x38)[0]
        if u1:
            self._publish_level(u1)

    def _monitor_tick(self):
        ch = self.monitor_ch
        if ch and (not self.tuned or self.tuned[0] != ch):
            rc, info = self.d.tune(KHZ[ch])   # one tune puts the chip on the channel; reads do the rest
            self._tuned_to(ch, self._tune_info(info, rc, KHZ[ch]))
            return
        self._read_level()

    def _tune(self, khz, tries_rule=None):
        """dtr100.DTR100.tune with the reference's retry rule; returns (rc, info, tries)."""
        rc, info = self.d.tune(khz)
        tries = 1
        rule = tries_rule or scan_tries_allowed
        while rc and tries < rule(info) and not self._interrupted():
            rc, info = self.d.tune(khz)
            tries += 1
        return rc, info, tries

    def _read_fic(self, seconds, want_ok=1):
        """FIC for up to `seconds` or until `want_ok` valid FIBs: (ok, bad, labels)."""
        ok = bad = 0
        labels = {}
        end = time.monotonic() + seconds
        while time.monotonic() < end and ok < want_ok:
            data = self.d.fic_read()
            if data is None:
                time.sleep(0.005)
                continue
            for i in range(0, len(data), 32):
                fib = data[i:i + 32]
                if fic.fib_ok(fib):
                    ok += 1
                    fic.parse_fib(fib, labels)
                else:
                    bad += 1
        return ok, bad, labels

    def _scan(self):
        found, log = [], []
        self._set(scan={"running": True, "step": 0, "total": len(CHANNELS), "channel": None, "found": 0, "log": log})
        for k, (name, khz) in enumerate(CHANNELS, 1):
            if self._interrupted():
                break
            self._upd("scan", step=k, channel=name)
            rc, info, tries = self._tune(khz)
            self._tuned_to(name, self._tune_info(info, rc, khz))
            entry = {"channel": name, "u1": info.get("u1"), "sync": info.get("sync"), "why": info.get("why"),
                     "q": info.get("q"), "tries": tries, "lock": rc == 0}
            if rc == 0:
                self.d.fic_enable()
                labels, ok, bad, _ = dtr100.read_service_list(self.d)
                if ok == 0 and tries < 3:  # locked but no valid FIB (first tune after a replug): retune once more
                    rc, info = self.d.tune(khz)
                    if rc == 0:
                        labels, ok, bad, _ = dtr100.read_service_list(self.d)
                sts = stations_from_labels(labels, name, khz) if ok else []
                found += sts
                entry.update(lock=rc == 0 and ok > 0, fib_ok=ok, fib_bad=bad, ensemble=labels.get("ensemble"),
                             stations=len(sts))
            log.append(entry)
            self._upd("scan", found=len(found), log=log)
        note = None
        if found:
            tmp = self.stations_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(found, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.stations_path)
        else:
            note = "Keine Sender gefunden. Die bisherige Liste bleibt erhalten."
        self._upd("scan", running=False, channel=None, note=note)

    def _play(self, st, sink, token=None):
        khz = st["freq"] // 1000
        play = {"running": True, "station": st, "token": token, "phase": "tune", "error": None, "tune": None,
                "signal": None, "bars": 0, "fib_ok": 0, "fib_bad": 0, "bytes": 0, "history": []}
        self._set(play=play)
        locked = False
        for attempt in range(3):           # tools/dtr100.py play(): up to three tunes
            if self._interrupted():
                return self._upd("play", running=False)
            rc, info = self.d.tune(khz)
            ti = self._tune_info(info, rc, khz)
            self._tuned_to(st["channel"], ti)
            self._upd("play", tune=ti)
            if rc:
                continue
            self.d.fic_enable()
            ok, bad, _ = self._read_fic(1.5)
            self._upd("play", fib_ok=ok, fib_bad=bad)
            if ok:                         # a lock without one valid FIB is retuned (findings 2026-09-25)
                locked = True
                break
        if not locked:
            t = self._st["play"]["tune"] or {}
            return self._upd("play", running=False, phase="nolock",
                             error=f"Kein Empfang auf {st['channel']}: {why_text(t)}")
        self.d.start_audio(st["sub"], st["bitrate"] * 3)
        self._upd("play", phase="audio")
        started = last_fic = last_stat = time.monotonic()
        total = fib_ok = fib_bad = 0
        hist = collections.deque(maxlen=120)
        try:
            while not self._interrupted():
                data, _ = self.d.msc_read()
                now = time.monotonic()
                if data:
                    try:
                        sink(data)
                    except (OSError, ValueError):  # decoder/ffmpeg gone (Windows: EINVAL as often as EPIPE)
                        break
                    total += len(data)
                    if not self.d.chip_audio:
                        self.delivered_once = True
                elif (not self.d.chip_audio and not self.delivered_once and total == 0 and now - started > 2.0):
                    self.d.use_chip_audio()  # Dtr100Tuner: this stick's MCU passes no audio; read from the chip
                    self.chip_audio_needed = True
                    self._set(path="Chip")
                else:
                    time.sleep(0.008)
                if now - last_fic > 0.25:  # FIC CRC for the diagnosis, as a scan reads it
                    last_fic = now
                    blk = self.d.fic_read()
                    if blk:
                        for i in range(0, len(blk), 32):
                            if fic.fib_ok(blk[i:i + 32]):
                                fib_ok += 1
                            else:
                                fib_bad += 1
                if now - last_stat > 1.0:
                    last_stat = now
                    self._read_level()
                    sig = self.d.signal()
                    hist.append(sig if sig is not None else SIGNAL_NONE)
                    self._upd("play", signal=sig, bars=signal_bars(sig), bytes=total, fib_ok=fib_ok,
                              fib_bad=fib_bad, history=list(hist), secs=round(now - started, 1))
        finally:
            try:
                self.d.stop_audio()
            finally:
                self._upd("play", running=False, phase="stopped")

    def _tune_info(self, info, rc, khz):
        """What the diagnosis shows about one tune: the vendor routine's own numbers plus the threshold u1 had to pass."""
        th = None
        if info.get("mode_bits") is not None and self.d.plan is not None:
            t = dtr100.DTR100._tune_thresholds(self.d.plan, info["mode_bits"], khz)
            th = t[1] if t else None       # u17: loop A's level gate (u15 applies only in the RF mode-2 tail)
        u15 = info.get("u15")
        ti = {"rc": rc, "lock": rc == 0, "u1": info.get("u1"), "threshold": th, "sync": info.get("sync"),
              "why": info.get("why"), "q": info.get("q"), "u15": u15, "snr": snr_db(u15) if rc == 0 else None,
              "mode": info.get("mode_bits"), "loopB": info.get("loopB_rounds"), "t": round(time.time(), 1)}
        ti["text"] = "eingerastet" if rc == 0 else why_text(ti)
        return ti

    def _measure(self, channel):
        """Tune the same channel over and over and report the vendor routine's numbers: the antenna placement tool."""
        khz = KHZ[channel]
        hist = collections.deque(maxlen=120)
        self._set(measure={"running": True, "channel": channel, "last": None, "history": [], "ensemble": None,
                           "fib_ok": 0, "fib_bad": 0, "count": 0})
        n = 0
        try:
            while not self._interrupted():
                rc, info = self.d.tune(khz)
                n += 1
                ti = self._tune_info(info, rc, khz)
                self._tuned_to(channel, ti)
                hist.append(ti["u1"] or 0)
                upd = {"last": ti, "history": list(hist), "count": n}
                if rc == 0:
                    self.d.fic_enable()
                    ok, bad, labels = self._read_fic(1.0, want_ok=24)
                    upd.update(fib_ok=ok, fib_bad=bad, ensemble=labels.get("ensemble"))
                self._upd("measure", **upd)
                time.sleep(0.15)
        finally:
            self._upd("measure", running=False)


def selftest():
    labels = {"ensemble": "SRG SSR D01 ", "services": {0x4DA1: "Radio SRF 1     ", 0x4DA2: "Data only", 0x4DA3: "MP2 UEP"},
              "comps": {0x4DA1: [{"ascty": 63, "subch": 3, "primary": True}],
                        0x4DA2: [{"ascty": 60, "subch": 9, "primary": True}],
                        0x4DA3: [{"ascty": 0, "subch": 4, "primary": True}]},
              "subch": {3: {"bitrate": 96}, 9: {"bitrate": 16}, 4: {"bitrate": None}}}
    sts = stations_from_labels(labels, "12A", 223936)
    assert sts == [{"name": "Radio SRF 1", "ensemble": "SRG SSR D01", "freq": 223936000, "sub": 3, "codec": "aac",
                    "bitrate": 96, "channel": "12A", "sid": 0x4DA1}], sts
    assert why_text({"why": "A: u1 1993 < 6500", "u1": 1993, "threshold": 6500}) == "Signal zu schwach (u1 1993, nötig 6500)"
    assert why_text({"why": "no sync"}) == "kein DAB-Signal erkannt" and "FIC" in why_text({"lock": True})
    assert scan_tries_allowed({"u1": 1602, "sync": 3}) == 3 and scan_tries_allowed({"sync": 3}) == 2
    assert scan_tries_allowed({"sync": 1}) == 1
    assert signal_bars(None) == 0 and signal_bars(2000) == 0 and signal_bars(150) == 4 and signal_bars(800) == 1
    assert snr_db(0) is None and snr_db(15) == 33.163 and snr_db(160) == 5.835 and snr_db(500) == 5.44
    assert len(SNR_15_160) == 146 and KHZ["12C"] == 227360 and len(CHANNELS) == 41
    body = bytes([0x01, 0x4D, 0x01]) + b"Radio SRF 1".ljust(16) + b"\xff\x00"   # FIG 1/1 service label
    raw = (bytes([1 << 5 | len(body)]) + body).ljust(30, b"\xff")
    crc = fic.crc16_ccitt(raw) ^ 0xFFFF
    lab = {}
    assert fic.fib_ok(raw + bytes([crc >> 8, crc & 0xFF]))
    fic.parse_fib(raw + bytes([crc >> 8, crc & 0xFF]), lab)
    assert lab["services"] == {0x4D01: "Radio SRF 1"}, lab
    print("radio selftest ok")


if __name__ == "__main__":
    selftest()
