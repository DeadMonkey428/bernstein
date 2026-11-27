# UI test harness: the real backend, ffmpeg, HTTP and window code, with two stand-ins for what needs a receivable
# multiplex: FakeRadio (locked tune figures, raw bytes to the decoder) and tools/fake_decoder.py (WAV + @DEC/@DLS/@SLS).
# run: DAB_DATA=<test dir with stations.json> python tools/ui_harness.py   -> prints the URL
import collections, importlib.machinery, importlib.util, math, os, random, sys, threading, time

TOOLS = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_loader("dab_radio", importlib.machinery.SourceFileLoader(
    "dab_radio", os.path.join(TOOLS, "..", "dab_radio.pyw")))
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
FAKE_DEC = os.path.join(TOOLS, "fake_decoder.py")
real_spawn = m.spawn


def spawn(args, **kw):
    if args[0] == m.DAB_AAC:
        args = [sys.executable, FAKE_DEC] + args[1:]
    return real_spawn(args, **kw)


m.spawn = spawn


class FakeRadio:
    """Same API as radio.Radio; a locked tune with plausible figures (from DABplay+'s findings: u1 10-30 k, q 4-17)."""

    def __init__(self, path):
        self.lock = threading.Lock()
        self.stop_ev = threading.Event()
        self._st = {"connected": True, "error": None, "fw": 4, "manufacturer": "wshtyr@126.com", "path": "MCU",
                    "job": None, "scan": None, "play": None, "measure": None,
                    "level": None}

    def state(self):
        import json
        with self.lock:
            return json.loads(json.dumps(self._st))

    def stop(self):
        self.stop_ev.set()

    def scan(self):
        pass

    def measure(self, ch):
        pass

    def monitor(self, ch):
        with self.lock:
            self._st["level"] = {"channel": ch, "u1": 18133, "threshold": 6500, "history": [17000, 18133], "t": time.time()}

    def play(self, st, sink, token=None):
        self.stop_ev.set()
        time.sleep(0.05)
        self.stop_ev = ev = threading.Event()
        threading.Thread(target=self._play, args=(st, sink, token, ev), daemon=True).start()

    def _play(self, st, sink, token, ev):
        tune = {"rc": 0, "lock": True, "u1": 18133, "threshold": 6500, "sync": 3, "why": None, "q": 4, "u15": 40,
                "snr": 19.61, "mode": 0, "loopB": 27, "text": "eingerastet"}
        p = {"running": True, "station": st, "token": token, "phase": "tune", "error": None, "tune": None,
             "signal": None, "bars": 0, "fib_ok": 0, "fib_bad": 0, "bytes": 0, "history": []}
        with self.lock:
            self._st["play"] = p
        time.sleep(0.6)
        p.update(tune=tune, phase="audio")
        hist, t0, fib = collections.deque(maxlen=120), time.time(), 0
        try:
            while not ev.is_set():
                sink(b"\0" * 360)           # the fake decoder drops it; real bytes would be a DAB+ sub-channel
                time.sleep(0.1)
                if time.time() - t0 > len(hist) + 1:
                    fib += 36
                    sig = int(150 + 60 * math.sin(len(hist) / 7) + random.randint(-20, 20))
                    hist.append(sig)
                    with self.lock:
                        p.update(signal=sig, bars=4 if sig < 180 else 3, fib_ok=fib - 1, fib_bad=1, history=list(hist))
        except OSError:
            pass
        finally:
            with self.lock:
                p.update(running=False, phase="stopped")


m.radio_mod.Radio = FakeRadio
sys.argv.append("--serve")
m.main()
