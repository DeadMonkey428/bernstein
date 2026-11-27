# Bernstein

DAB+-Radio für Windows, für die günstigen USB-DAB-Sticks, die als „Android DAB Dongle“ verkauft werden. Gemeint ist die Raontech-MTV318-Familie mit USB-ID `16c0:05dc`. Die App ist eine einzige exe ohne Installation. Beim Start lädt sie nichts aus dem Netz und öffnet kein Konsolenfenster.

Funktionen:

- Sendersuchlauf über Band III (5A–13F), mit Senderliste nach Multiplex
- Wiedergabe von DAB+ (HE-AAC); DAB-Sender mit MP2 nur mit Langform-Unterkanälen, siehe Einschränkungen
- Radiotext (DLS) mit Interpret und Titel aus DL Plus
- Slideshow mit Senderlogos und Albumcovern
- Antennenpegel live, Signalbalken und Signalqualität
- Diagnose mit SNR, FIC-CRC, Kanalfehlerrate, Demodulator-Lock und Einrast-Test
- Hell- und Dunkelmodus, im Dunkelmodus mit bernsteinfarbenem Display

## Installation

1. **Treiber, einmalig:** Der Stick braucht unter Windows den WinUSB-Treiber.
   1. [Zadig](https://zadig.akeo.ie/) starten.
   2. *Options → List All Devices* wählen.
   3. Den Stick mit USB-ID `16C0 05DC` auswählen.
   4. *WinUSB* wählen und *Replace Driver* klicken.
2. `Bernstein.exe` von den [Releases](https://github.com/DeadMonkey428/bernstein/releases/latest) herunterladen und starten.

## Bedienung

1. **Suchlauf:** Er dauert unter einer Minute. Die Senderliste bleibt gespeichert.
2. **Sender wählen:** Ein Klick genügt, die Wiedergabe startet sofort. Radiotext und Bilder erscheinen, sobald der Sender sie schickt. Das dauert je nach Sender ein paar Sekunden bis über eine Minute.
3. **Signalbalken unten:** Sie zeigen den Antennenpegel auf dem aktuellen Kanal. Gelb heisst: zu schwach zum Einrasten.

### Kein Empfang? Zuerst den Antennenpegel ansehen

*Diagnose → Antennenpegel* zeigt live, wie viel DAB-Signal am Chip ankommt. Der Wert ist die Signalmetrik u1 aus der Tuning-Routine des Herstellers.

| u1 | Bedeutung |
|---|---|
| unter 300 | Rauschen: auf diesem Kanal kommt nichts an |
| 300–6500 | Signal vorhanden, aber zu schwach zum Einrasten |
| ab 6500 | Einrasten möglich |
| 10 000–30 000 | guter Empfang |

Bei Werten unter 6500:

- Antenne ganz ausziehen und senkrecht stellen.
- Mit dem Stick ans Fenster gehen oder höher.
- Den Stick über eine USB-Verlängerung vom PC weg verlegen, denn PCs und Netzteile stören.

In Gebäuden ist das Signal oft zehnmal schwächer als draussen. Der *Einrast-Test* stimmt den Kanal immer wieder komplett ab und zeigt, wie oft das Einrasten gelingt.

## Wo die Daten liegen

Alles liegt in `%LOCALAPPDATA%\Bernstein\`:

- `stations.json`: die Senderliste
- `prefs.json`: Einstellungen wie Theme, letzter Sender, Lautstärke und Tab
- `slides\`: Bilder der laufenden Slideshow

Wer neu anfangen will, löscht diesen Ordner.

## Selbst bauen

Voraussetzungen:

- [MSYS2](https://www.msys2.org/) unter `C:\msys64`
- Python 3, dazu `pip install pywebview pyinstaller pyusb`

Gebaut wird aus Git Bash:

```sh
./build.sh
```

Das Skript erledigt der Reihe nach:

1. Es baut `dab_aac.exe`, den DAB+-Decoder, statisch mit MinGW UCRT64.
2. Es baut einmalig ein schlankes ffmpeg 9.1 (Eingang WAV, LOAS und MP3; Ausgang MP3). Mindestens Version 9.x ist nötig, weil ältere Versionen SBR bei 960-Sample-Frames überspringen. DAB+ klänge dann dumpf und mono.
3. Es führt den Selbsttest aus und packt alles mit PyInstaller in `../dist/Bernstein.exe`.

Für die Entwicklung lässt sich die App auch ohne Packen starten:

- `python dab_radio.pyw` öffnet das App-Fenster.
- `python dab_radio.pyw --serve` öffnet kein Fenster, sondern gibt eine URL für den Browser aus.

`dab_aac.exe`, `ffmpeg.exe` und `libusb-1.0.dll` müssen dafür im Ordner liegen.

## Aufbau

```
Stick ──USB──> radio.py ──MSC-Bytes──> dab_aac.exe ──WAV──> ffmpeg ──MP3──> dab_radio.pyw (HTTP) ──> ui.html im WebView2-Fenster
                 │                       └── @DLS / @SLS / @DEC (Radiotext, Bilder, Decoder-Status)
                 └── dabplayplus/ (Treiber, FIC, PAD)
```

| Datei | Aufgabe |
|---|---|
| `radio.py` | Ein Thread besitzt den Stick: Verbinden, Suchlauf, Wiedergabe, Pegel-Monitor, Einrast-Test. Er baut auf dem Referenztreiber auf und ergänzt dessen dokumentierte Fixes: Retune bei Lock ohne gültige FIBs, Chip-Audio-Fallback und Neuversuche. |
| `dabplayplus/` | `dtr100.py`, `fic.py` und `pad.py` unverändert aus [jvspier/dabplayplus](https://github.com/jvspier/dabplayplus), dazu die Initialisierungstabellen in `tables.json` |
| `dab_aac.cpp` | DAB+-Decoder: Superframes mit Reed-Solomon, FAAD2 und PAD, also DLS, DL Plus und MOT-Slideshow |
| `dab_radio.pyw` | Lokaler HTTP-Server (nur 127.0.0.1) und das pywebview-Fenster |
| `ui.html` | Die Oberfläche, eine Datei ohne Frameworks |
| `tools/stick_test.py` | Tests der Radio-Logik gegen einen simulierten Stick |
| `tools/ui_harness.py` | Tests der Oberfläche mit simuliertem Radio und Decoder |

Die Tests laufen mit `python tools/stick_test.py` und `python dab_radio.pyw --test`.

Die Tuning-Routine ist bewusst nicht nachgebaut: `tune()` aus DABplay+ ist eine wörtliche Portierung der Hersteller-Routine `FUN_00072400` mit Loop A, Loop B, den Latch-Bits und dem Qualitätsurteil. Frühere eigene Initialisierungen meldeten falsche Locks.

## Einschränkungen

- Bei DAB-Sendern im alten MP2-Format mit Kurzform-Unterkanälen (UEP) fehlt in der FIC die Bitrate. Sie erscheinen deshalb nicht in der Senderliste.
- Unterstützt ist nur Band III, kein L-Band und kein UKW.
- Getestet ist die App mit einem einzigen Stick: Firmware-Level 4, Hersteller-String `wshtyr@126.com`. Andere Sticks derselben Familie sollten funktionieren, sind aber nicht geprüft.

## Herkunft und Lizenzen

- Entstanden als Fork von [chrisjohnson1988/dab-radio](https://github.com/chrisjohnson1988/dab-radio), Linux-Kommandozeilen-Tools für tvheadend. Diese Tools sind hier entfernt. Sie stehen noch in der Git-Historie und im Original-Repo.
- Treiber, FIC und PAD stammen aus [jvspier/dabplayplus](https://github.com/jvspier/dabplayplus) (MIT, siehe `dabplayplus/LICENSE`).
- Der DAB+-Decoder, also Superframe, PAD und MOT, stammt aus [dablin](https://github.com/Opendigitalradio/dablin) von Stefan Pöschel (GPL 3).
- In der exe gebündelt sind ausserdem: FAAD2 (GPL 2), ffmpeg mit LAME (LGPL), libusb (LGPL 2.1) und pyusb (BSD).

Weil GPL-Teile enthalten sind, steht das Projekt als Ganzes unter der GPL 3, siehe `LICENSE`. Die Fehlerkorrektur in `fec/` behält ihre eigene LGPL-Lizenz.
