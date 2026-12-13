#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""FM-1 Capture — by qb

Shows the M-VAVE FM-1's screen big on a Linux computer and records it to a
video, with the FM-1's own USB audio, over the single USB cable.

The screen comes from the firmware over USB MIDI SysEx, using the FM-1 Mirror
protocol (Patrick F. Kellogg's screen_mirror, which Anemoïa includes):
    computer -> FM-1   F0 7D 'F' 'S' 00 F7   "keep sending" (about once a second)
                       F0 7D 'F' 'S' 01 F7   the same, and repaint the whole screen
    FM-1 -> computer   F0 7D 'F' 'S' 01 rl rh cl ch {n c0 c1 c2}... F7   one row, run-length RGB565
The audio is the FM-1's USB audio input (class compliant), read through
PipeWire / PulseAudio. ffmpeg does the encoding.

Needs: python3-tkinter, ffmpeg, alsa-lib (always there), pactl (for audio).
Run:   fm1-capture            (window)
       fm1-capture --list     (MIDI ports and audio sources it sees)
"""
import argparse
import ctypes
import ctypes.util
import datetime
import json
import os
import select
import shutil
import signal
import subprocess
import sys
import threading
import time

W = H = 240
APP = "FM-1 Capture"
NAME_HINTS = ("felucca", "anemoia", "anemoïa", "fm-1", "fm1", "m-vave", "mvave", "sloop", "dinghy")
HELLO = bytes([0xF0, 0x7D, ord("F"), ord("S"), 0x00, 0xF7])
HELLO_FULL = bytes([0xF0, 0x7D, ord("F"), ord("S"), 0x01, 0xF7])


def looks_like_fm1(*names):
    s = " ".join(n.lower() for n in names if n)
    return any(h in s for h in NAME_HINTS)


# ---------------------------------------------------------------- the screen

class Screen:
    """240x240 RGB picture, filled from the mirror's row messages."""

    def __init__(self):
        self.fb = bytearray(W * H * 3)
        self.lock = threading.Lock()
        self.dirty = False
        self.rows_seen = 0
        self.version = 0
        self.last_update = 0.0
        self._colours = {}

    def _rgb(self, c):
        v = self._colours.get(c)
        if v is None:
            r, g, b = (c >> 11) & 31, (c >> 5) & 63, c & 31
            v = bytes(((r * 527 + 23) >> 6, (g * 259 + 33) >> 6, (b * 527 + 23) >> 6))
            self._colours[c] = v
        return v

    def message(self, m):
        """One complete SysEx (F0 ... F7). Returns True if it was a screen row."""
        n = len(m)
        if n < 11 or m[1] != 0x7D or m[2] != 0x46 or m[3] != 0x53 or m[4] != 0x01:
            return False
        y = m[5] | m[6] << 7
        x = m[7] | m[8] << 7
        if y >= H:
            return True
        i, end = 9, n - 1
        with self.lock:
            fb = self.fb
            while i + 4 <= end and x < W:
                run = m[i]
                c = m[i + 1] | m[i + 2] << 7 | (m[i + 3] & 3) << 14
                i += 4
                if run == 0:
                    continue
                run = min(run, W - x)
                o = (y * W + x) * 3
                fb[o:o + 3 * run] = self._rgb(c) * run
                x += run
            self.dirty = True
            self.version += 1
            self.rows_seen += 1
            self.last_update = time.monotonic()
        return True

    def snapshot(self):
        with self.lock:
            return bytes(self.fb)


# ---------------------------------------------------------------- ALSA sequencer (ctypes, no extra package)

class SeqEvent(ctypes.Structure):          # snd_seq_event_t, 28 bytes; data.ext is packed {u32 len; void *ptr}
    _pack_ = 1
    _fields_ = [("type", ctypes.c_uint8), ("flags", ctypes.c_uint8), ("tag", ctypes.c_uint8),
                ("queue", ctypes.c_uint8), ("time", ctypes.c_uint8 * 8),
                ("src_client", ctypes.c_uint8), ("src_port", ctypes.c_uint8),
                ("dst_client", ctypes.c_uint8), ("dst_port", ctypes.c_uint8),
                ("ext_len", ctypes.c_uint32), ("ext_ptr", ctypes.c_void_p)]


assert ctypes.sizeof(SeqEvent) == 28


class PollFd(ctypes.Structure):
    _fields_ = [("fd", ctypes.c_int), ("events", ctypes.c_short), ("revents", ctypes.c_short)]


EV_SYSEX = 130
EV_LENGTH_VARIABLE = 1 << 2
QUEUE_DIRECT = 253
ADDR_SUBSCRIBERS = 254
ADDR_UNKNOWN = 253
CAP_READ, CAP_WRITE, CAP_SUBS_READ, CAP_SUBS_WRITE = 1, 2, 32, 64
CAP_NO_EXPORT = 128
TYPE_APPLICATION = 1 << 20
EAGAIN, ENOSPC = 11, 28


class Seq:
    def __init__(self):
        path = ctypes.util.find_library("asound") or "libasound.so.2"
        a = self.a = ctypes.CDLL(path)
        vp, ip, cp = ctypes.c_void_p, ctypes.c_int, ctypes.c_char_p
        for name, res, args in [
            ("snd_seq_open", ip, [ctypes.POINTER(vp), cp, ip, ip]),
            ("snd_seq_set_client_name", ip, [vp, cp]),
            ("snd_seq_client_id", ip, [vp]),
            ("snd_seq_create_simple_port", ip, [vp, cp, ctypes.c_uint, ctypes.c_uint]),
            ("snd_seq_nonblock", ip, [vp, ip]),
            ("snd_seq_poll_descriptors_count", ip, [vp, ctypes.c_short]),
            ("snd_seq_poll_descriptors", ip, [vp, ctypes.POINTER(PollFd), ctypes.c_uint, ctypes.c_short]),
            ("snd_seq_client_info_malloc", ip, [ctypes.POINTER(vp)]),
            ("snd_seq_client_info_set_client", None, [vp, ip]),
            ("snd_seq_client_info_get_client", ip, [vp]),
            ("snd_seq_client_info_get_name", cp, [vp]),
            ("snd_seq_query_next_client", ip, [vp, vp]),
            ("snd_seq_port_info_malloc", ip, [ctypes.POINTER(vp)]),
            ("snd_seq_port_info_set_client", None, [vp, ip]),
            ("snd_seq_port_info_set_port", None, [vp, ip]),
            ("snd_seq_port_info_get_port", ip, [vp]),
            ("snd_seq_port_info_get_name", cp, [vp]),
            ("snd_seq_port_info_get_capability", ctypes.c_uint, [vp]),
            ("snd_seq_query_next_port", ip, [vp, vp]),
            ("snd_seq_client_info_free", None, [vp]),
            ("snd_seq_port_info_free", None, [vp]),
            ("snd_seq_connect_from", ip, [vp, ip, ip, ip]),
            ("snd_seq_connect_to", ip, [vp, ip, ip, ip]),
            ("snd_seq_event_output_direct", ip, [vp, ctypes.POINTER(SeqEvent)]),
            ("snd_seq_event_input", ip, [vp, ctypes.POINTER(ctypes.POINTER(SeqEvent))]),
        ]:
            f = getattr(a, name)
            f.restype, f.argtypes = res, args
        self.h = vp()
        if a.snd_seq_open(ctypes.byref(self.h), b"default", 3, 0) < 0:
            raise OSError("cannot open the ALSA sequencer (is the snd-seq module loaded?)")
        a.snd_seq_set_client_name(self.h, APP.encode())
        self.me = a.snd_seq_client_id(self.h)
        self.port = a.snd_seq_create_simple_port(
            self.h, b"screen", CAP_READ | CAP_WRITE | CAP_SUBS_READ | CAP_SUBS_WRITE, TYPE_APPLICATION)
        if self.port < 0:
            raise OSError("cannot create a sequencer port")
        a.snd_seq_nonblock(self.h, 1)
        n = a.snd_seq_poll_descriptors_count(self.h, select.POLLIN)
        pfds = (PollFd * n)()
        a.snd_seq_poll_descriptors(self.h, pfds, n, select.POLLIN)
        self.fds = [p.fd for p in pfds]

    def ports(self):
        """[(client, port, client_name, port_name)] of every port we could talk to both ways."""
        a, out = self.a, []
        ci, pi = ctypes.c_void_p(), ctypes.c_void_p()
        a.snd_seq_client_info_malloc(ctypes.byref(ci))
        a.snd_seq_port_info_malloc(ctypes.byref(pi))
        a.snd_seq_client_info_set_client(ci, -1)
        while a.snd_seq_query_next_client(self.h, ci) >= 0:
            c = a.snd_seq_client_info_get_client(ci)
            if c == self.me or c == 0:
                continue
            cname = (a.snd_seq_client_info_get_name(ci) or b"").decode("utf-8", "replace")
            a.snd_seq_port_info_set_client(pi, c)
            a.snd_seq_port_info_set_port(pi, -1)
            while a.snd_seq_query_next_port(self.h, pi) >= 0:
                cap = a.snd_seq_port_info_get_capability(pi)
                need = CAP_READ | CAP_SUBS_READ | CAP_WRITE | CAP_SUBS_WRITE
                if cap & need != need or cap & CAP_NO_EXPORT:
                    continue
                pname = (a.snd_seq_port_info_get_name(pi) or b"").decode("utf-8", "replace")
                out.append((c, a.snd_seq_port_info_get_port(pi), cname, pname))
        a.snd_seq_client_info_free(ci)
        a.snd_seq_port_info_free(pi)
        return out

    def connect(self, client, port):
        a = self.a
        a.snd_seq_connect_from(self.h, self.port, client, port)   # errors when already connected: harmless
        a.snd_seq_connect_to(self.h, self.port, client, port)

    def send_sysex(self, data):
        buf = ctypes.create_string_buffer(bytes(data), len(data))
        ev = SeqEvent()
        ev.type, ev.flags, ev.queue = EV_SYSEX, EV_LENGTH_VARIABLE, QUEUE_DIRECT
        ev.src_port = self.port
        ev.dst_client, ev.dst_port = ADDR_SUBSCRIBERS, ADDR_UNKNOWN
        ev.ext_len, ev.ext_ptr = len(data), ctypes.cast(buf, ctypes.c_void_p)
        return self.a.snd_seq_event_output_direct(self.h, ctypes.byref(ev)) >= 0

    def read_sysex_chunks(self):
        """Every SysEx chunk waiting now; None in the list marks an overrun (lost data)."""
        out, evp = [], ctypes.POINTER(SeqEvent)()
        while True:
            r = self.a.snd_seq_event_input(self.h, ctypes.byref(evp))
            if r == -EAGAIN:
                return out
            if r == -ENOSPC:
                out.append(None)
                continue
            if r < 0:
                return out
            ev = evp.contents
            if ev.type == EV_SYSEX and ev.ext_len and ev.ext_ptr:
                out.append(ctypes.string_at(ev.ext_ptr, ev.ext_len))


class Link(threading.Thread):
    """Finds the FM-1, says hello every second, turns its SysEx into screen rows."""

    def __init__(self, screen, port_hint=None):
        super().__init__(daemon=True)
        self.screen, self.port_hint = screen, (port_hint or "").lower()
        self.status = "Starting…"
        self.device = None
        self.want_full = True
        self.error = None
        self._halt = threading.Event()

    def stop(self):
        self._halt.set()

    def request_full(self):
        self.want_full = True

    def _pick(self, ports):
        for c, p, cn, pn in ports:
            label = f"{cn} / {pn}".lower()
            if self.port_hint and (self.port_hint in label or self.port_hint == f"{c}:{p}"):
                return c, p, cn, pn
        if self.port_hint:
            return None
        for c, p, cn, pn in ports:
            if looks_like_fm1(cn, pn):
                return c, p, cn, pn
        return None

    def run(self):
        try:
            seq = Seq()
        except OSError as e:
            self.error = self.status = str(e)
            return
        poller = select.poll()
        for fd in seq.fds:
            poller.register(fd, select.POLLIN)
        pending, last_hello, last_scan = bytearray(), 0.0, 0.0
        while not self._halt.is_set():
            now = time.monotonic()
            if now - last_scan >= 2.0:
                last_scan = now
                found = self._pick(seq.ports())
                if found and (self.device is None or found[:2] != self.device[:2]):
                    seq.connect(found[0], found[1])
                    self.want_full = True
                    last_hello = 0.0
                self.device = found
                if not found:
                    self.status = "Looking for the FM-1… (plug it in with USB)"
            if self.device and now - last_hello >= 1.0:
                last_hello = now
                full, self.want_full = self.want_full, False
                seq.send_sysex(HELLO_FULL if full else HELLO)
                live = now - self.screen.last_update < 3.5 if self.screen.rows_seen else False
                name = self.device[2]
                self.status = (f"{name}: screen live" if live else
                               f"{name} found, waiting for its screen (its firmware must support FM-1 Mirror)")
            poller.poll(100)
            for chunk in seq.read_sysex_chunks():
                if chunk is None:                 # we fell behind: ask for a clean repaint
                    self.want_full = True
                    pending.clear()
                    continue
                for b in chunk:
                    if b == 0xF0:
                        pending[:] = b"\xf0"
                    elif pending:
                        pending.append(b)
                        if b == 0xF7:
                            self.screen.message(pending)
                            pending.clear()
                        elif len(pending) > 512:
                            pending.clear()


# ---------------------------------------------------------------- audio sources (PipeWire / PulseAudio)

def audio_sources():
    """[(name, description)], the FM-1 first."""
    if not shutil.which("pactl"):
        return []
    out = []
    try:
        j = subprocess.run(["pactl", "-f", "json", "list", "sources"], capture_output=True, text=True, timeout=5)
        if j.returncode == 0 and j.stdout.strip().startswith("["):
            out = [(s.get("name", ""), s.get("description") or s.get("name", "")) for s in json.loads(j.stdout)]
    except (OSError, ValueError, subprocess.SubprocessError):
        out = []
    if not out:
        try:
            t = subprocess.run(["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=5)
            for line in t.stdout.splitlines():
                f = line.split("\t")
                if len(f) > 1:
                    out.append((f[1], f[1]))
        except (OSError, subprocess.SubprocessError):
            pass
    out = [s for s in out if s[0]]
    out.sort(key=lambda s: (not looks_like_fm1(*s), s[0].endswith(".monitor"), s[1].lower()))
    return out


# ---------------------------------------------------------------- recording (ffmpeg)

def ffmpeg_encoders():
    try:
        r = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, timeout=10)
        return {ln.split()[1] for ln in r.stdout.splitlines() if len(ln.split()) > 1 and ln.startswith(" ")}
    except (OSError, subprocess.SubprocessError):
        return set()


def pick_codec(enc):
    """(extension, video args, audio args) for the best encoder this ffmpeg has."""
    if "libx264" in enc:
        v = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-tune", "animation"]
        ext = "mp4"
    elif "libvpx-vp9" in enc:
        v = ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "20", "-deadline", "realtime", "-cpu-used", "8",
             "-row-mt", "1"]
        ext = "webm"
    elif "libopenh264" in enc:          # (Fedora's can be a stub that encodes nothing: VP9 first)
        v = ["-c:v", "libopenh264", "-b:v", "12M"]
        ext = "mp4"
    else:
        v = ["-c:v", "mpeg4", "-q:v", "2"]
        ext = "mp4"
    if ext == "webm":
        a = ["-c:a", "libopus", "-b:a", "192k"] if "libopus" in enc else ["-c:a", "libvorbis", "-q:a", "6"]
    else:
        a = ["-c:a", "aac", "-b:a", "256k"]
    return ext, v + ["-pix_fmt", "yuv420p"], a


class Recorder:
    """Encodes the screen (and the sound) with ffmpeg.

    The screen's changes are kept with the time they were seen. The sound is read here (parec), and the
    time its first sample was captured is worked out from when the samples arrive (never before they were
    captured). Frame k is then the screen as it was 1/fps * k after that first sample, and there are
    exactly as many frames as the samples last: picture and sound stay together, however late or bursty
    the sound comes and however long ffmpeg takes to start. Both go to ffmpeg through pipes, each from
    its own queue, so nothing waits on ffmpeg's reading order."""

    RATE, CH = 48000, 2

    def __init__(self, screen, out_dir, size, fps, audio, av_offset_ms=0):
        self.screen, self.out_dir, self.size, self.fps = screen, out_dir, size, fps
        self.audio, self.av_offset_ms = audio, av_offset_ms
        self.proc = self.parec = None
        self.path = self.error = None
        self.frames = 0
        self._vq, self._aq = [], []
        self._cv = threading.Condition()
        self._halt = threading.Event()
        self._threads = []
        self._hist = []            # [(time seen, picture)], oldest first
        self._t0 = None            # the time of frame 0 (the first sample)

    @property
    def running(self):
        return self.proc is not None

    def start(self):
        if not shutil.which("ffmpeg"):
            raise RuntimeError("ffmpeg is not installed (sudo dnf install ffmpeg-free)")
        if self.audio and not shutil.which("parec"):
            raise RuntimeError("parec is missing (sudo dnf install pulseaudio-utils)")
        ext, vargs, aargs = pick_codec(ffmpeg_encoders())
        os.makedirs(self.out_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        self.path = os.path.join(self.out_dir, f"FM-1 {stamp}.{ext}")
        cmd = ["ffmpeg", "-hide_banner", "-loglevel", "warning", "-y",
               "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-framerate", str(self.fps),
               "-i", "pipe:0"]
        afd_r = afd_w = None
        if self.audio:
            afd_r, afd_w = os.pipe()
            if self.av_offset_ms:
                cmd += ["-itsoffset", f"{self.av_offset_ms / 1000:.3f}"]
            cmd += ["-f", "s16le", "-ar", str(self.RATE), "-ac", str(self.CH), "-i", f"pipe:{afd_r}"]
        cmd += ["-vf", f"scale={self.size}:{self.size}:flags=neighbor", *vargs]
        if self.audio:
            cmd += ["-map", "0:v", "-map", "1:a", *aargs]
        if ext == "mp4":
            cmd += ["-movflags", "+faststart"]
        cmd += [self.path]
        self.log_path = os.path.join(self.out_dir, ".fm1-capture-ffmpeg.log")
        self.log = open(self.log_path, "w")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=self.log,
                                     pass_fds=(afd_r,) if afd_r is not None else ())
        self.frames, self.error = 0, None
        self.t_start = time.monotonic()
        self._halt.clear()
        self._hist = [(time.monotonic() - 10.0, self.screen.snapshot())]
        self._t0 = None
        self._threads = [threading.Thread(target=self._write_video, daemon=True),
                         threading.Thread(target=self._watch, daemon=True)]
        if self.audio:
            os.close(afd_r)
            self._afd = afd_w
            self.parec = subprocess.Popen(
                ["parec", f"--device={self.audio}", "--format=s16le", f"--rate={self.RATE}",
                 f"--channels={self.CH}", "--latency-msec=20", "--raw"],
                stdout=subprocess.PIPE, stderr=self.log)
            self._threads += [threading.Thread(target=self._read_audio, daemon=True),
                              threading.Thread(target=self._write_audio, daemon=True)]
        else:
            self._threads.append(threading.Thread(target=self._clock, daemon=True))
        for t in self._threads:
            t.start()

    def _watch(self):                      # the screen's changes, with when they were seen
        seen = self.screen.version
        while not self._halt.is_set():
            v = self.screen.version
            if v != seen:
                seen = v
                snap = self.screen.snapshot()
                with self._cv:
                    self._hist.append((time.monotonic(), snap))
            self._halt.wait(0.004)

    def _take_frames(self, upto):
        """Queue frames until `upto` exist: frame k is the screen as it was at t0 + k / fps."""
        with self._cv:
            h = self._hist
            while self.frames < upto:
                t = self._t0 + self.frames / self.fps
                i = 0
                while i + 1 < len(h) and h[i + 1][0] <= t:
                    i += 1
                del h[:i]                      # older pictures are never needed again
                self._vq.append(h[0][1])
                self.frames += 1
            self._cv.notify_all()

    def _clock(self):                      # picture only: frames by the clock
        self._t0 = time.monotonic()
        while not self._halt.is_set():
            self._take_frames(int((time.monotonic() - self._t0) * self.fps) + 1)
            self._halt.wait(0.5 / self.fps)
        self._finish()

    def _read_audio(self):                 # sound: as many frames as the samples last
        fd, got, bpf = self.parec.stdout.fileno(), 0, 2 * self.CH
        while not self._halt.is_set():
            try:
                b = os.read(fd, 3840)
            except OSError:
                b = b""
            now = time.monotonic()
            if not b:
                if not self._halt.is_set():
                    self.error = self._log_tail() or f"could not record from {self.audio}"
                break
            with self._cv:
                self._aq.append(b)
                self._cv.notify_all()
            got += len(b)
            t0 = now - got / bpf / self.RATE       # the first sample was captured at t0 or before
            if self._t0 is None or t0 < self._t0:
                self._t0 = t0
            self._take_frames(got // bpf * self.fps // self.RATE + 1)
        self._finish()

    def _finish(self):
        with self._cv:
            self._vq.append(None)
            self._aq.append(None)
            self._cv.notify_all()

    def _pop(self, q):
        with self._cv:
            while not q:
                self._cv.wait()
            return q.pop(0)

    def _write_video(self):
        try:
            while (f := self._pop(self._vq)) is not None:
                self.proc.stdin.write(f)
        except (BrokenPipeError, ValueError, OSError):
            self.error = self.error or self._log_tail() or "ffmpeg stopped"
            self._halt.set()
        try:
            self.proc.stdin.close()
        except OSError:
            pass

    def _write_audio(self):
        try:
            while (b := self._pop(self._aq)) is not None:
                while b:
                    b = b[os.write(self._afd, b):]
        except OSError:
            self.error = self.error or self._log_tail() or "ffmpeg stopped"
            self._halt.set()
        os.close(self._afd)

    def _log_tail(self):
        try:
            with open(self.log_path) as f:
                lines = [ln.strip() for ln in f if ln.strip() and "Guessed Channel Layout" not in ln]
            return lines[-1] if lines else ""
        except OSError:
            return ""

    def elapsed(self):
        return self.frames / self.fps

    def silent(self):
        """True when the sound source has sent nothing for 3 s since the start."""
        return bool(self.audio) and self.frames == 0 and time.monotonic() - self.t_start > 3.0

    def alive(self):
        return self.proc is not None and self.proc.poll() is None and not self.error

    def stop(self):
        if not self.proc:
            return None
        self._halt.set()
        if self.parec:
            self.parec.terminate()
        for t in self._threads:
            t.join(timeout=10)
        try:
            self.proc.wait(timeout=15)
        except subprocess.TimeoutExpired:
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.parec:
            try:
                self.parec.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.parec.kill()
            self.parec = None
        code = self.proc.returncode
        self.proc = None
        self.log.close()
        if code != 0 and not self.error:
            self.error = self._log_tail() or f"ffmpeg exited with {code}"
        return self.path


# ---------------------------------------------------------------- window

def ppm(frame):
    return b"P6 %d %d 255\n" % (W, H) + frame


class App:
    ZOOMS = (2, 3, 4)
    SIZES = (720, 960, 1200, 1440, 1920)

    def __init__(self, args):
        import tkinter as tk
        from tkinter import ttk
        self.tk, self.args = tk, args
        self.screen = Screen()
        self.link = Link(self.screen, args.port)
        self.link.start()
        self.rec = None
        self.root = root = tk.Tk()
        root.title(f"{APP} — by qb")
        root.configure(bg="#111")
        self.zoom = tk.IntVar(value=args.zoom)
        self.size = tk.IntVar(value=args.size)
        self.sources = [("", "No audio (video only)")] + audio_sources()
        self.audio_label = tk.StringVar()
        want = args.audio
        if args.no_audio:
            pick = self.sources[0]
        elif want:
            pick = next((s for s in self.sources if want.lower() in (s[0] + s[1]).lower()), (want, want))
            if pick not in self.sources:
                self.sources.append(pick)
        else:
            pick = next((s for s in self.sources[1:] if looks_like_fm1(*s)), self.sources[0])
        self.audio_label.set(pick[1])

        self.canvas = tk.Canvas(root, width=W * args.zoom, height=H * args.zoom, bg="black", highlightthickness=0)
        self.canvas.pack(padx=12, pady=(12, 6))
        self.img = None
        self.img_item = self.canvas.create_image(0, 0, anchor="nw")
        self.msg_item = self.canvas.create_text(W * args.zoom // 2, H * args.zoom // 2, fill="#888",
                                                text="Waiting for the FM-1's screen…", font=("Sans", 13))

        bar = tk.Frame(root, bg="#111")
        bar.pack(fill="x", padx=12)
        self.rec_btn = tk.Button(bar, text="● Record", width=12, command=self.toggle_record, bg="#7a1414",
                                 fg="white", activebackground="#a01c1c", activeforeground="white", relief="flat",
                                 font=("Sans", 11, "bold"))
        self.rec_btn.pack(side="left")
        tk.Button(bar, text="Screenshot", command=self.screenshot, relief="flat").pack(side="left", padx=6)
        tk.Button(bar, text="Open folder", command=self.open_folder, relief="flat").pack(side="left")
        self.time_lbl = tk.Label(bar, text="", fg="#ff5555", bg="#111", font=("Monospace", 12, "bold"))
        self.time_lbl.pack(side="right")

        opts = tk.Frame(root, bg="#111")
        opts.pack(fill="x", padx=12, pady=6)
        lab = dict(bg="#111", fg="#bbb")
        tk.Label(opts, text="Audio:", **lab).grid(row=0, column=0, sticky="w")
        self.audio_box = ttk.Combobox(opts, textvariable=self.audio_label, state="readonly", width=46,
                                      values=[s[1] for s in self.sources])
        self.audio_box.grid(row=0, column=1, columnspan=3, sticky="we", padx=4)
        tk.Button(opts, text="↻", command=self.refresh_sources, relief="flat", width=2).grid(row=0, column=4)
        tk.Label(opts, text="Video size:", **lab).grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Combobox(opts, textvariable=self.size, state="readonly", width=7,
                     values=self.SIZES).grid(row=1, column=1, sticky="w", padx=4, pady=(4, 0))
        tk.Label(opts, text="View:", **lab).grid(row=1, column=2, sticky="e", pady=(4, 0))
        ttk.Combobox(opts, textvariable=self.zoom, state="readonly", width=4,
                     values=self.ZOOMS).grid(row=1, column=3, sticky="w", padx=4, pady=(4, 0))
        self.zoom.trace_add("write", lambda *_: self.rezoom())

        self.status = tk.Label(root, text="", anchor="w", bg="#111", fg="#8c8", font=("Sans", 9))
        self.status.pack(fill="x", padx=12, pady=(0, 2))
        self.out_lbl = tk.Label(root, text=f"Saving to {args.out}", anchor="w", bg="#111", fg="#777",
                                font=("Sans", 9))
        self.out_lbl.pack(fill="x", padx=12, pady=(0, 10))

        root.bind("<r>", lambda e: self.toggle_record())
        root.bind("<s>", lambda e: self.screenshot())
        root.bind("<f>", lambda e: self.link.request_full())
        root.protocol("WM_DELETE_WINDOW", self.quit)
        signal.signal(signal.SIGINT, lambda *_: root.after(0, self.quit))
        self.tick()

    def rezoom(self):
        z = self.zoom.get()
        self.canvas.config(width=W * z, height=H * z)
        self.canvas.coords(self.msg_item, W * z // 2, H * z // 2)
        self.screen.dirty = True

    def refresh_sources(self):
        cur = self.audio_label.get()
        self.sources = [("", "No audio (video only)")] + audio_sources()
        self.audio_box.config(values=[s[1] for s in self.sources])
        if cur not in [s[1] for s in self.sources]:
            self.audio_label.set(next((s[1] for s in self.sources[1:] if looks_like_fm1(*s)), self.sources[0][1]))

    def audio_name(self):
        lbl = self.audio_label.get()
        return next((s[0] for s in self.sources if s[1] == lbl), "")

    def tick(self):
        tk = self.tk
        if self.screen.dirty:
            self.screen.dirty = False
            base = tk.PhotoImage(data=ppm(self.screen.snapshot()), format="PPM")
            z = self.zoom.get()
            self.img = base.zoom(z, z) if z > 1 else base
            self.canvas.itemconfig(self.img_item, image=self.img)
            self.canvas.itemconfig(self.msg_item, state="hidden")
        st = self.link.status
        if self.rec and self.rec.running:
            t = self.rec.elapsed()
            self.time_lbl.config(text=f"● REC {int(t // 60):02d}:{int(t % 60):02d}")
            if self.rec.silent():
                self.rec.error = (f"no sound came from \"{self.audio_label.get()}\": "
                                  "pick another audio source, or \"No audio\"")
            if self.rec.error or not self.rec.alive():
                err = self.rec.error or "ffmpeg stopped"
                self.stop_record()
                st = f"Recording stopped: {err}"
                self.show_status(st, error=True)
        if not (self.rec and self.rec.error):
            self.show_status(st, error=bool(self.link.error))
        self.root.after(33, self.tick)

    def show_status(self, text, error=False):
        self.status.config(text=text, fg="#e66" if error else "#8c8")

    def toggle_record(self):
        if self.rec and self.rec.running:
            self.stop_record()
        else:
            self.start_record()

    def start_record(self):
        self.link.request_full()
        self.rec = Recorder(self.screen, self.args.out, int(self.size.get()), self.args.fps, self.audio_name(),
                            self.args.av_offset)
        try:
            self.rec.start()
        except Exception as e:      # noqa: BLE001 — show anything that stops the start
            self.rec = None
            self.show_status(f"Cannot record: {e}", error=True)
            return
        self.rec_btn.config(text="Stop", bg="#c01818")
        self.out_lbl.config(text=f"Recording to {self.rec.path}")

    def stop_record(self):
        if not self.rec:
            return
        self.rec_btn.config(text="Saving…", state="disabled")
        self.root.update_idletasks()
        path = self.rec.stop()
        self.rec_btn.config(text="● Record", bg="#7a1414", state="normal")
        self.time_lbl.config(text="")
        if path and os.path.exists(path) and self.rec.frames == 0:
            os.remove(path)                     # (an empty file: nothing was recorded)
        if path and os.path.exists(path) and os.path.getsize(path) > 0:
            self.out_lbl.config(text=f"Saved {path}")
        else:
            self.out_lbl.config(text="Nothing was saved")

    def screenshot(self):
        os.makedirs(self.args.out, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H-%M-%S")
        path = os.path.join(self.args.out, f"FM-1 {stamp}.png")
        z = max(1, int(self.size.get()) // W)
        base = self.tk.PhotoImage(data=ppm(self.screen.snapshot()), format="PPM")
        (base.zoom(z, z) if z > 1 else base).write(path, format="png")
        self.out_lbl.config(text=f"Saved {path}")

    def open_folder(self):
        os.makedirs(self.args.out, exist_ok=True)
        subprocess.Popen(["xdg-open", self.args.out], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def quit(self):
        if self.rec and self.rec.running:
            self.stop_record()
        self.link.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def default_out():
    try:
        r = subprocess.run(["xdg-user-dir", "VIDEOS"], capture_output=True, text=True, timeout=3)
        base = r.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        base = ""
    if not base or base == os.path.expanduser("~"):
        base = os.path.expanduser("~/Videos")
    return os.path.join(base, "FM-1")


def list_everything():
    print("MIDI ports (ALSA sequencer):")
    try:
        for c, p, cn, pn in Seq().ports():
            print(f"  {c}:{p}  {cn} / {pn}" + ("   <- FM-1" if looks_like_fm1(cn, pn) else ""))
    except OSError as e:
        print(f"  {e}")
    print("Audio sources (PipeWire / PulseAudio):")
    srcs = audio_sources()
    if not srcs:
        print("  none found (is pactl installed? sudo dnf install pulseaudio-utils)")
    for name, desc in srcs:
        print(f"  {name}\n      {desc}" + ("   <- FM-1" if looks_like_fm1(name, desc) else ""))
    print("ffmpeg:", shutil.which("ffmpeg") or "not installed",
          "| video codec:", pick_codec(ffmpeg_encoders())[1][1] if shutil.which("ffmpeg") else "-")


def main():
    ap = argparse.ArgumentParser(description="Show and record the M-VAVE FM-1's screen and sound over USB.")
    ap.add_argument("--list", action="store_true", help="list MIDI ports and audio sources, then quit")
    ap.add_argument("--port", help="MIDI port to use (part of its name, or client:port) if not found by itself")
    ap.add_argument("--audio", help="audio source to record (part of its name)")
    ap.add_argument("--no-audio", action="store_true", help="record the picture only")
    ap.add_argument("--out", default=default_out(), help="folder for videos and screenshots")
    ap.add_argument("--size", type=int, default=1440, help="video width/height in pixels (default 1440)")
    ap.add_argument("--fps", type=int, default=30, help="video frame rate (default 30)")
    ap.add_argument("--zoom", type=int, default=3, help="size of the live view (2-4, default 3)")
    ap.add_argument("--av-offset", type=int, default=0,
                    help="delay the sound by this many ms (negative: earlier) if it is out of sync")
    args = ap.parse_args()
    if args.list:
        list_everything()
        return
    try:
        import tkinter  # noqa: F401
    except ImportError:
        sys.exit("Tkinter is missing: sudo dnf install python3-tkinter")
    App(args).run()


if __name__ == "__main__":
    main()
