# FM-1 Capture — by qb

See your M-VAVE FM-1's screen big on your Fedora computer, and record it as a video **with the FM-1's sound**, all
through the one USB cable. No camera, no capture card.

- **Live view** of the 240×240 screen, ×2 to ×4.
- **Record**: a sharp, pixel-perfect video (720 to 1920 px square, 1440 by default — good for YouTube), with the
  FM-1's own USB audio, in sync.
- **Screenshot**: a PNG at the video's size.

## What the FM-1 needs

A firmware that sends its screen over USB with the **FM-1 Mirror** protocol. **Anemoïa does, every release** (it comes
from the Dinghy base), and so does any firmware that includes Patrick F. Kellogg's `screen_mirror`. With a firmware that
doesn't, the app still finds the FM-1 but says it is waiting for its screen.

The sound is the FM-1's USB audio input (Anemoïa has it), so nothing needs plugging into your Focusrite. You can
also choose any other input (your Focusrite, say) in the **Audio** list.

## Install (once)

Download this repository (green **Code** button → **Download ZIP**, or `git clone https://github.com/HijolGit/FM-1-capture`), open a terminal in its folder, and run:

```
bash install.sh
```

It asks for your password to install what's missing (`python3-tkinter`, `pulseaudio-utils`, `ffmpeg-free`), then adds
**FM-1 Capture** to your applications menu. Nothing to compile.

## Use

1. Plug in the FM-1 with USB and open **FM-1 Capture**. The screen shows up within a second or two.
2. Check that **Audio** says the FM-1 (it's usually named *Felucca*). Pick **No audio** for a silent video.
3. Press **Record** (or the `R` key), play, then **Stop**. The video lands in `~/Videos/FM-1/`.
4. **Screenshot** (or `S`) saves a PNG. `F` asks the FM-1 to repaint its whole screen.

**Open folder** shows your recordings.

Recording costs the FM-1 almost nothing: it only sends the parts of the screen that change, and only while the app is
open. Close the app and it stops sending after 3 seconds.

## Video format

With Fedora's own ffmpeg the videos are **WebM (VP9 + Opus)**: YouTube, Kdenlive, Shotcut, VLC and Firefox all take
them. If you have the full ffmpeg from RPM Fusion, they are **MP4 (H.264 + AAC)** instead.

## If something's off

- **"Looking for the FM-1…"** — check the cable (some are charge-only) and that the FM-1 is on. Run
  `fm1-capture --list` in a terminal: it lists every MIDI port and audio source it sees. If the FM-1 has another name,
  start it with `fm1-capture --port "that name"`.
- **"Found, waiting for its screen"** — the firmware doesn't send its screen (see above).
- **"No sound came from …"** — pick another source in **Audio**, or click ↻ to refresh the list after plugging in.
- **Sound slightly ahead or behind the picture** — start it with `fm1-capture --av-offset 40` (sound 40 ms later) or
  `--av-offset -40` (earlier).
- Other options: `fm1-capture --help` (output folder, size, frame rate…).

## Remove

```
bash uninstall.sh
```

## Credits

Screen protocol: **FM-1 Mirror** by Patrick F. Kellogg (MIT), built into Anemoïa via Dinghy. Encoding by ffmpeg.
FM-1 Capture is MIT licensed.
