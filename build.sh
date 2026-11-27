#!/bin/bash
# Builds "Bernstein.exe" (one file, no runtime downloads) into ../dist.
# Needs: MSYS2 at C:\msys64, Python 3 with pywebview + pyinstaller (pip install pywebview pyinstaller).
# Run from Git Bash or MSYS2:  ./build.sh
set -e
cd "$(dirname "$0")"
HERE_W=$(cygpath -w "$PWD")
MSYS="/c/msys64/usr/bin/bash.exe"
PY=${PY:-python}

# 1) the DAB+ decoder (static, MinGW UCRT64). dab_scan/dab_mp2 aren't built: they drive the stick with the old
#    omri-usb init, which the app no longer uses (radio.py + dabplayplus/ do)
MSYSTEM=UCRT64 "$MSYS" -lc "cd '$PWD' && pacman -S --noconfirm --needed mingw-w64-ucrt-x86_64-gcc mingw-w64-ucrt-x86_64-libusb mingw-w64-ucrt-x86_64-libiconv mingw-w64-ucrt-x86_64-faad2 make >/dev/null && make CC=gcc CXX=g++ LDFLAGS=-static 'LDLIBS=-lfaad -liconv' dab_aac"

# 2) slim ffmpeg (~3 MB): LOAS/MP2 in, MP3 out. release/9.x is needed: older ffmpeg skips SBR at
#    960-sample frames, i.e. DAB+ HE-AAC would play dull and mono.
# rebuild when missing or built without the wav input dab_aac now produces
if ! ./ffmpeg.exe -hide_banner -demuxers 2>/dev/null | grep -q " wav "; then
  MSYSTEM=UCRT64 "$MSYS" -lc "pacman -S --noconfirm --needed diffutils git mingw-w64-ucrt-x86_64-lame mingw-w64-ucrt-x86_64-pkgconf >/dev/null
    set -e; mkdir -p '$PWD/../build' && cd '$PWD/../build'
    [ -d ffmpeg-src ] || git clone -q --depth 1 -b release/9.1 https://github.com/FFmpeg/FFmpeg ffmpeg-src
    cd ffmpeg-src
    ./configure --disable-everything --disable-autodetect --disable-network --disable-doc --disable-debug \
      --disable-ffplay --disable-ffprobe --disable-x86asm --enable-static --disable-shared \
      --extra-ldflags=-static --pkg-config-flags=--static --enable-libmp3lame \
      --enable-protocol=pipe,file --enable-demuxer=loas,mp3,wav --enable-muxer=mp3 \
      --enable-parser=aac_latm,aac,mpegaudio \
      --enable-decoder=aac_latm,aac,mp2,mp2float,mp3float,pcm_s16le --enable-encoder=libmp3lame \
      --enable-filter=aresample,aformat,anull,format,abuffer,abuffersink --enable-swresample >/dev/null
    make -j8 ffmpeg.exe >/dev/null && strip ffmpeg.exe && cp ffmpeg.exe '$PWD/'"
fi

# 3) self-check, then one exe. The stick is driven from Python (radio.py + dabplayplus/, needs pyusb and the
#    libusb DLL); dab_aac.exe only decodes. dab_scan/dab_mp2 stay in the repo as CLI tools but aren't shipped.
cp /c/msys64/ucrt64/bin/libusb-1.0.dll .
$PY dab_radio.pyw --test
$PY -m PyInstaller --noconfirm --clean --onefile --windowed --name "Bernstein" --icon "$HERE_W\\dab_radio.ico" \
  --add-data "$HERE_W\\ui.html;." --add-data "$HERE_W\\fonts;fonts" --add-data "$HERE_W\\dabplayplus;dabplayplus" \
  --add-binary "$HERE_W\\dab_aac.exe;." --add-binary "$HERE_W\\ffmpeg.exe;." --add-binary "$HERE_W\\libusb-1.0.dll;." \
  --hidden-import usb.backend.libusb1 --hidden-import usb.backend.libusb0 --hidden-import usb.backend.openusb \
  --hidden-import argparse \
  --distpath ../dist --workpath ../build --specpath ../build dab_radio.pyw
ls -la "../dist/Bernstein.exe"
