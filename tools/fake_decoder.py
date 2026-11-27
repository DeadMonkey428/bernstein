# Fake dab_aac for UI tests: speaks dab_aac's protocol (WAV on stdout, @DEC/@DLS/@SLS on stderr).
# Reads and drops stdin like the real decoder does with sub-channel bytes. args: bitrate -sls <dir>
import json, math, os, random, struct, sys, threading, time
from PIL import Image, ImageDraw, ImageFont

args = sys.argv[1:]
sls = args[args.index("-sls") + 1] if "-sls" in args else None
sr = 48000
out, err = sys.stdout.buffer, sys.stderr
threading.Thread(target=lambda: [None for _ in iter(lambda: sys.stdin.buffer.read(4096), b'')], daemon=True).start()


def rec(kind, payload):
    err.write(f"@{kind} {payload}\n"); err.flush()


def slide(n, title, colors):
    img = Image.new("RGB", (320, 240), colors[0])
    d = ImageDraw.Draw(img)
    for y in range(240):  # vertical gradient
        t = y / 239
        d.line([(0, y), (320, y)], fill=tuple(int(a + (b - a) * t) for a, b in zip(colors[0], colors[1])))
    d.ellipse((110, 50, 210, 150), outline=(255, 255, 255), width=6)
    d.ellipse((150, 90, 170, 110), fill=(255, 255, 255))
    try:
        f = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 22)
    except OSError:
        f = ImageFont.load_default()
    d.text((160, 190), title, fill=(255, 255, 255), font=f, anchor="mm")
    name = f"slide-{n}.jpg"
    img.save(os.path.join(sls, name), quality=88)
    rec("SLS", name)


out.write(b"RIFF" + struct.pack("<I", 0xFFFFFFFF) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 2, sr, sr * 4, 4, 16)
          + b"data" + struct.pack("<I", 0xFFFFFFFF))
t0, sent, last_stat, fib, sf, rs, events = time.time(), 0, 0, 0, 0, 0, set()
notes = [220, 277.18, 329.63, 440]
while True:
    now = time.time() - t0
    # 100 ms of a soft chord with a slow pulse, roughly music-shaped for the visualizer
    chunk = bytearray()
    for i in range(sr // 10):
        s = (sent + i) / sr
        env = 0.55 + 0.45 * math.sin(s * 2 * math.pi * 1.8) ** 2
        v = sum(math.sin(2 * math.pi * f * s) / (k + 1) for k, f in enumerate(notes)) * 3500 * env
        v += random.uniform(-900, 900)
        chunk += struct.pack("<hh", int(v), int(v * 0.9))
    out.write(chunk); out.flush()
    sent += sr // 10
    if now - last_stat >= 1:
        last_stat = now
        fib += 36; sf += 8; rs += random.randint(0, 6)
        rec("DEC", json.dumps({"sf_ok": sf - 1, "sf_bad": 1, "rs": rs, "sync": 1,
                               "fmt": "HE-AAC v2, 48 kHz Stereo @ 96 kBit/s"}))
    for at, act in ((1.2, "slide1"), (2.0, "dls1"), (9.0, "news")):
        if now >= at and act not in events:
            events.add(act)
            if act == "slide1" and sls:
                slide(1, "Blue Hour Session", ((22, 40, 90), (180, 70, 120)))
            elif act == "dls1":
                rec("DLS", json.dumps({"text": "Jetzt: Nils Frahm mit Says", "running": 1,
                                       "tags": [{"type": "ITEM.TITLE", "text": "Says"}, {"type": "ITEM.ARTIST", "text": "Nils Frahm"}]}))
            elif act == "news":
                rec("DLS", json.dumps({"text": "Nachrichten: Neuer Rekord beim Zürcher Silvesterlauf", "running": 0,
                                       "tags": [{"type": "INFO.NEWS", "text": "Neuer Rekord beim Zürcher Silvesterlauf"}]}))
    time.sleep(0.095)
