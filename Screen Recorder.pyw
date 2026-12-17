"""Screen Recorder - a small window around ffmpeg. Needs only Python and ffmpeg.

Each stretch between pauses is recorded to its own file. When you stop, the
pieces are joined without re-encoding, so pausing costs no quality. Sound is
captured alongside through Windows itself and lined up with the video by clock.
"""
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.request
import uuid
import webbrowser
import zipfile
from ctypes import wintypes
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP_NAME = "Screen Recorder"
VERSION = "1.1.0"
ICON = Path(__file__).resolve().with_name("icon.ico")
if getattr(sys, "frozen", False):  # running as the .exe
    PROGRAM_FOLDER = Path(sys.executable).parent
    SETTINGS_FILE = Path(os.environ["APPDATA"]) / APP_NAME / "settings.json"
else:
    PROGRAM_FOLDER = Path(__file__).resolve().parent
    SETTINGS_FILE = PROGRAM_FOLDER / "settings.json"
DATA_FOLDER = Path(os.environ.get("LOCALAPPDATA", Path.home())) / APP_NAME
# The official Windows build, pinned so that nothing else is ever run.
FFMPEG_URL = ("https://github.com/GyanD/codexffmpeg/releases/download/9.1/"
              "ffmpeg-9.1-essentials_build.zip")
FFMPEG_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
FFMPEG_SIZE = 119_467_219
DEFAULT_FOLDER = Path.home() / "Videos" / "Screen Recordings"
HIGH, LOSSLESS = "High (plays anywhere)", "Lossless (large files)"
FRAME_RATES = ("30", "60", "144")
# Each hotkey is [modifiers, virtual key code]; these are Ctrl+Shift+F9 / F10.
MOD_ALT, MOD_CTRL, MOD_SHIFT, MOD_WIN = 1, 2, 4, 8
DEFAULT_HOTKEYS = {"record": [MOD_CTRL | MOD_SHIFT, 0x78],
                   "pause": [MOD_CTRL | MOD_SHIFT, 0x79]}
MIN_SIZE = 32
NO_MIC = "Off"
AUDIO_RATE, AUDIO_FRAME = 48000, 4  # 16-bit stereo: 4 bytes per frame
RED, AMBER = "#e5383b", "#f4a21b"

user32 = ctypes.WinDLL("user32", use_last_error=True)


# ---------------------------------------------------------------- Windows bits

def enable_dpi_awareness():
    """Make tkinter and ffmpeg agree on real pixels when display scaling is on."""
    user32.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
    if not user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
        user32.SetProcessDPIAware()


def list_monitors():
    """Every monitor as (x, y, width, height)."""
    found = []
    callback_type = ctypes.WINFUNCTYPE(
        wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
        ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)

    def callback(_monitor, _dc, rect, _param):
        r = rect.contents
        found.append((r.left, r.top, r.right - r.left, r.bottom - r.top))
        return True

    user32.EnumDisplayMonitors(None, None, callback_type(callback), 0)
    return found


def monitor_at(x, y, monitors):
    for m in monitors:
        if m[0] <= x < m[0] + m[2] and m[1] <= y < m[1] + m[3]:
            return m
    return monitors[0]


def hide_from_capture(window, hidden):
    """Keep a window visible on screen but absent from recordings."""
    window.update_idletasks()
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
    hwnd = user32.GetAncestor(window.winfo_id(), 2)  # GA_ROOT
    user32.SetWindowDisplayAffinity(hwnd, 0x11 if hidden else 0)


# --------------------------------------------------------------------- Hotkeys

MODIFIER_KEYS = {0x10, 0x11, 0x12, 0x5B, 0x5C, *range(0xA0, 0xA6)}
KEY_NAMES = {0x08: "Backspace", 0x09: "Tab", 0x0D: "Enter", 0x13: "Pause",
             0x20: "Space", 0x21: "Page Up", 0x22: "Page Down", 0x23: "End",
             0x24: "Home", 0x25: "Left", 0x26: "Up", 0x27: "Right", 0x28: "Down",
             0x2C: "Print Screen", 0x2D: "Insert", 0x2E: "Delete", 0x91: "Scroll Lock",
             **{0x60 + n: f"Num {n}" for n in range(10)},
             **{0x70 + n: f"F{n + 1}" for n in range(24)}}
# Keys that are safe as a hotkey on their own, because they don't type anything.
STANDALONE_KEYS = {0x13, 0x2C, 0x2D, 0x91, *range(0x70, 0x88)}


def hotkey_text(hotkey):
    modifiers, key = hotkey
    names = [name for bit, name in ((MOD_CTRL, "Ctrl"), (MOD_SHIFT, "Shift"),
                                    (MOD_ALT, "Alt"), (MOD_WIN, "Win")) if modifiers & bit]
    if key in KEY_NAMES:
        names.append(KEY_NAMES[key])
    else:
        char = user32.MapVirtualKeyW(key, 2) & 0xFFFF  # VK to character
        names.append(chr(char).upper() if char > 32 else f"Key {key}")
    return "+".join(names)


def held_modifiers():
    down = lambda key: user32.GetKeyState(key) & 0x8000
    return ((MOD_CTRL if down(0x11) else 0) | (MOD_SHIFT if down(0x10) else 0)
            | (MOD_ALT if down(0x12) else 0)
            | (MOD_WIN if down(0x5B) or down(0x5C) else 0))


class Hotkeys:
    """System-wide hotkeys. Windows ties them to one thread, so they get their own."""

    WM_HOTKEY, WM_APP, NO_REPEAT = 0x0312, 0x8000, 0x4000

    def __init__(self, events):
        self.events = events
        self.requests = queue.Queue()
        ready = threading.Event()
        threading.Thread(target=self._run, args=(ready,), daemon=True).start()
        ready.wait()

    def set(self, hotkeys):
        """Replace the active hotkeys; returns the names Windows refused."""
        reply = queue.Queue()
        self.requests.put((dict(hotkeys), reply))
        user32.PostThreadMessageW(self.thread_id, self.WM_APP, 0, 0)
        return reply.get()

    def _run(self, ready):
        message = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(message), None, 0, 0, 0)  # creates the queue
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        ready.set()
        active = []
        while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
            if message.message == self.WM_HOTKEY:
                self.events.put(("hotkey", active[message.wParam]))
            elif message.message == self.WM_APP:
                wanted, reply = self.requests.get()
                for number in range(len(active)):
                    user32.UnregisterHotKey(None, number)
                active = list(wanted)
                reply.put([name for number, name in enumerate(active)
                           if not user32.RegisterHotKey(
                               None, number, wanted[name][0] | self.NO_REPEAT,
                               wanted[name][1])])


# ----------------------------------------------------------------------- Sound
# Windows' audio API (WASAPI) is made of COM objects, called here by the position
# of each method in the object's function table.

ole32 = ctypes.OleDLL("ole32")


class GUID(ctypes.Structure):
    _fields_ = [("data", ctypes.c_ubyte * 16)]

    def __init__(self, text):
        super().__init__((ctypes.c_ubyte * 16)(*uuid.UUID(text).bytes_le))


class PropertyKey(ctypes.Structure):
    _fields_ = [("guid", GUID), ("number", wintypes.DWORD)]


class PropVariant(ctypes.Structure):
    _fields_ = [("type", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("text", ctypes.c_void_p), ("extra", ctypes.c_void_p)]


class WaveFormat(ctypes.Structure):
    _pack_ = 1
    _fields_ = [("tag", ctypes.c_ushort), ("channels", ctypes.c_ushort),
                ("rate", ctypes.c_uint), ("bytes_per_second", ctypes.c_uint),
                ("frame_size", ctypes.c_ushort), ("bits", ctypes.c_ushort),
                ("extra_size", ctypes.c_ushort)]


ENUMERATOR_CLASS = GUID("BCDE0395-E52F-467C-8E3D-C4579291692E")
ENUMERATOR = GUID("A95664D2-9614-4F35-A746-DE8DB63617E6")
AUDIO_CLIENT = GUID("1CB9AD4C-DBFA-4C32-B178-C2F568A703B2")
CAPTURE_CLIENT = GUID("C8ADBD64-E71E-48A0-A4DE-185C395CD317")
FRIENDLY_NAME = PropertyKey(GUID("A45C254E-DF1C-4EFD-8020-67D146A850E0"), 14)
SPEAKERS, MICROPHONES = 0, 1


class Com:
    """A COM object pointer, released when Python drops it."""

    def __init__(self):
        self.pointer = ctypes.c_void_p()

    def call(self, index, *args):
        table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
        method = ctypes.WINFUNCTYPE(ctypes.HRESULT, ctypes.c_void_p,
                                    *[type(a) for a in args])(table.contents[index])
        return method(self.pointer, *args)  # raises OSError on failure

    def get(self, index, *args):
        """Call a method whose last argument returns another object."""
        result = Com()
        self.call(index, *args, ctypes.pointer(result.pointer))
        return result

    def __del__(self):
        if self.pointer:
            table = ctypes.cast(self.pointer, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table.contents[2])(self.pointer)


def device_enumerator():
    result = Com()
    ole32.CoCreateInstance(ctypes.byref(ENUMERATOR_CLASS), None, 1,
                           ctypes.byref(ENUMERATOR), ctypes.byref(result.pointer))
    return result


def device_id(device):
    text = ctypes.c_void_p()
    device.call(5, ctypes.pointer(text))
    value = ctypes.wstring_at(text.value)
    ole32.CoTaskMemFree(text)
    return value


def list_microphones():
    """Connected microphones as {name: id}."""
    found = {}

    def work():
        ole32.CoInitializeEx(None, 0)
        try:
            devices = device_enumerator().get(3, ctypes.c_int(MICROPHONES), wintypes.DWORD(1))
            count = ctypes.c_uint()
            devices.call(3, ctypes.pointer(count))
            for number in range(count.value):
                device = devices.get(4, ctypes.c_uint(number))
                name = PropVariant()
                device.get(4, wintypes.DWORD(0)).call(
                    5, ctypes.pointer(FRIENDLY_NAME), ctypes.pointer(name))
                found[ctypes.wstring_at(name.text)] = device_id(device)
                ole32.PropVariantClear(ctypes.byref(name))
        except OSError:
            pass  # no sound hardware

    # tkinter's thread uses a different COM mode, so use a thread of our own.
    thread = threading.Thread(target=work)
    thread.start()
    thread.join()
    return found


class AudioCapture:
    """Records one sound source to raw 48 kHz stereo, laid out by the clock.

    Windows sends nothing at all while the PC is silent, so every packet is
    placed by its timestamp and the gaps are left as silence.
    """

    TOLERANCE = AUDIO_RATE * 30 // 1000  # ignore timestamp jitter below 30 ms

    def __init__(self, path, label, microphone_id=None):
        self.path, self.label, self.microphone_id = path, label, microphone_id
        self.problem = None
        self.frames = 0
        self.started = time.perf_counter_ns()
        self.stopping = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.thread.join(5)

    def _run(self):
        ole32.CoInitializeEx(None, 0)
        opened = False
        with open(self.path, "wb") as self.file:
            while not self.stopping.is_set():
                try:
                    stream = self._open()
                    opened, self.problem = True, None
                    self._read(*stream)
                except OSError as error:  # unplugged or switched: try again
                    if not opened:
                        self.problem = f"{self.label} couldn't be recorded: {error.strerror}"
                    stream = None
                    self.stopping.wait(0.5)

    def _device(self, enumerator):
        if self.microphone_id:
            return enumerator.get(5, ctypes.c_wchar_p(self.microphone_id))
        return enumerator.get(4, ctypes.c_int(SPEAKERS), ctypes.c_int(0))

    def _open(self):
        enumerator = device_enumerator()
        device = self._device(enumerator)
        client = device.get(3, ctypes.pointer(AUDIO_CLIENT), wintypes.DWORD(1),
                            ctypes.c_void_p())
        wanted = WaveFormat(1, 2, AUDIO_RATE, AUDIO_RATE * AUDIO_FRAME, AUDIO_FRAME, 16, 0)
        flags = 0x88000000  # let Windows convert to the format we ask for
        if not self.microphone_id:
            flags |= 0x00020000  # loopback: record what the speakers play
        client.call(3, ctypes.c_int(0), wintypes.DWORD(flags), ctypes.c_longlong(20_000_000),
                    ctypes.c_longlong(0), ctypes.pointer(wanted), ctypes.c_void_p())
        capture = client.get(14, ctypes.pointer(CAPTURE_CLIENT))
        client.call(10)  # Start
        return enumerator, device_id(device), client, capture

    def _read(self, enumerator, current_id, _client, capture):
        data, count, flags = ctypes.c_void_p(), ctypes.c_uint(), wintypes.DWORD()
        position, stamp = ctypes.c_ulonglong(), ctypes.c_ulonglong()
        next_check = time.monotonic() + 1
        while True:
            last_round = self.stopping.wait(0.01)
            while True:
                capture.call(5, ctypes.pointer(count))  # GetNextPacketSize
                if not count.value:
                    break
                capture.call(3, ctypes.pointer(data), ctypes.pointer(count),
                             ctypes.pointer(flags), ctypes.pointer(position),
                             ctypes.pointer(stamp))
                silent = flags.value & 2
                sound = (bytes(count.value * AUDIO_FRAME) if silent
                         else ctypes.string_at(data.value, count.value * AUDIO_FRAME))
                when = (time.perf_counter_ns() - count.value * 1_000_000_000 // AUDIO_RATE
                        if flags.value & 4 else stamp.value * 100)
                capture.call(4, count)  # ReleaseBuffer
                self._place(sound, when)
            if last_round:
                return
            if not self.microphone_id and time.monotonic() > next_check:
                next_check = time.monotonic() + 1
                if device_id(self._device(enumerator)) != current_id:
                    return  # the default speakers changed: follow them

    def _place(self, sound, when):
        ahead = (when - self.started) * AUDIO_RATE // 1_000_000_000 - self.frames
        if ahead > self.TOLERANCE:
            self.file.seek(ahead * AUDIO_FRAME, os.SEEK_CUR)  # reads back as silence
            self.frames += ahead
        elif ahead < -self.TOLERANCE:
            sound = sound[-ahead * AUDIO_FRAME:]
        self.file.write(sound)
        self.frames += len(sound) // AUDIO_FRAME


def clock_offset_ns():
    """Wall clock minus performance counter, both in nanoseconds."""
    now = ctypes.c_ulonglong()
    ctypes.windll.kernel32.GetSystemTimePreciseAsFileTime(ctypes.byref(now))
    return (now.value - 116444736000000000) * 100 - time.perf_counter_ns()


def append_audio(source, skip, length, target):
    """Copy exactly `length` frames from frame `skip`, filling in silence."""
    if skip < 0:
        lead = min(-skip, length)
        target.write(bytes(lead * AUDIO_FRAME))
        skip, length = 0, length - lead
    remaining = length * AUDIO_FRAME
    with open(source, "rb") as file:
        file.seek(skip * AUDIO_FRAME)
        while remaining:
            chunk = file.read(min(remaining, 1 << 20)) or bytes(min(remaining, 1 << 20))
            target.write(chunk)
            remaining -= len(chunk)


# ---------------------------------------------------------------------- ffmpeg

def even_area(area):
    """Video encoders need even dimensions."""
    x, y, w, h = area
    return x, y, w - w % 2, h - h % 2


def capture_command(ffmpeg, area, use_ddagrab, fps, lossless, use_nvenc, target):
    x, y, w, h = area
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-y"]
    if use_ddagrab:
        # ddagrab misses frames when polled at exactly the target rate. Polling
        # faster and thinning on the GPU gives a steady rate with no gaps.
        source = (f"ddagrab=output_idx=0:framerate={fps * 8}:draw_mouse=1:"
                  f"offset_x={x}:offset_y={y}:video_size={w}x{h},"
                  f"fps={fps},hwdownload,format=bgra")
    else:
        # Slower, but works everywhere and takes plain desktop coordinates.
        cmd += ["-f", "gdigrab", "-framerate", str(fps), "-draw_mouse", "1",
                "-offset_x", str(x), "-offset_y", str(y),
                "-video_size", f"{w}x{h}", "-i", "desktop"]
        source = f"[0:v]fps={fps},format=bgra"

    # Log the wall-clock time of the first frame, to line the sound up with it.
    stamp = "setpts='PTS+if(eq(N,0),0*print(RTCTIME,16),0)',fps="
    source = source.replace("fps=", stamp, 1)

    if lossless:
        encode = ["-c:v", "libx264rgb", "-preset", "ultrafast", "-qp", "0"]
    else:
        source += (",scale=out_color_matrix=bt709:out_range=tv:"
                   "flags=accurate_rnd+full_chroma_int,format=yuv420p,"
                   "setparams=color_primaries=bt709:color_trc=bt709:"
                   "colorspace=bt709:range=tv")
        if use_nvenc and 160 <= w <= 4096 and 64 <= h <= 4096:
            encode = ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq",
                      "-rc", "constqp", "-qp", "14"]
        else:
            encode = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "12"]
        encode += ["-bf", "0"]

    return cmd + ["-filter_complex", source, *encode, "-g", str(fps * 2),
                  "-stats_period", "0.1", "-progress", "pipe:1",
                  # Fragments keep the file readable even if ffmpeg is killed.
                  "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
                  "-frag_duration", "500000", "-flush_packets", "1", str(target)]


def ffmpeg_can(ffmpeg, *arguments):
    """Whether a tiny trial run succeeds on this PC."""
    try:
        return subprocess.run(
            [ffmpeg, "-loglevel", "error", *arguments, "-f", "null", "-"],
            stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
            creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def find_ffmpeg():
    """Next to the app, then installed on the PC, then downloaded by us."""
    beside, downloaded = PROGRAM_FOLDER / "ffmpeg.exe", DATA_FOLDER / "ffmpeg.exe"
    if beside.exists():
        return str(beside)
    return shutil.which("ffmpeg") or (str(downloaded) if downloaded.exists() else None)


class Cancelled(Exception):
    pass


def download_ffmpeg(report, cancelled):
    """Download, verify and unpack ffmpeg.exe. Leaves nothing behind on failure."""
    DATA_FOLDER.mkdir(parents=True, exist_ok=True)
    archive, unpacked = DATA_FOLDER / "ffmpeg.zip.part", DATA_FOLDER / "ffmpeg.exe.part"
    try:
        digest, received = hashlib.sha256(), 0
        request = urllib.request.Request(FFMPEG_URL, headers={"User-Agent": "screen-recorder"})
        with urllib.request.urlopen(request, timeout=30) as response, \
                open(archive, "wb") as file:
            while chunk := response.read(1 << 18):
                if cancelled.is_set():
                    raise Cancelled
                file.write(chunk)
                digest.update(chunk)
                received += len(chunk)
                report("downloading", received)
        if digest.hexdigest() != FFMPEG_SHA256:
            raise RuntimeError("The download was incomplete or damaged.")
        report("unpacking", received)
        with zipfile.ZipFile(archive) as bundle:
            name = next(n for n in bundle.namelist() if n.endswith("/bin/ffmpeg.exe"))
            with bundle.open(name) as source, open(unpacked, "wb") as target:
                while chunk := source.read(1 << 20):
                    if cancelled.is_set():
                        raise Cancelled
                    target.write(chunk)
        os.replace(unpacked, DATA_FOLDER / "ffmpeg.exe")
    finally:
        archive.unlink(missing_ok=True)
        unpacked.unlink(missing_ok=True)


FIRST_FRAME = r"(\d{16})\.\d+$"  # microseconds, as logged by capture_command


class Segment:
    """One running ffmpeg capture. Reports back through a queue."""

    def __init__(self, command, log_path, events, audio):
        self.recorded_us = self.video_frames = 0
        self.log_path, self.audio = log_path, audio
        self.clock_offset = clock_offset_ns()
        self.launched = time.perf_counter_ns()
        with open(log_path, "wb") as log:
            self.process = subprocess.Popen(
                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        threading.Thread(target=self._watch, args=(events,), daemon=True).start()

    def _watch(self, events):
        for line in self.process.stdout:
            key, _, value = line.decode("ascii", "replace").strip().partition("=")
            if key == "out_time_us" and value.isdigit():
                self.recorded_us = int(value)
            elif key == "frame" and value.isdigit():
                self.video_frames = int(value)
        self.process.wait()
        for capture in self.audio:
            capture.stop()
        events.put(("segment_ended", self))

    def stop(self):
        """Ask ffmpeg to finish the file; kill it only if it hangs."""
        try:
            self.process.stdin.write(b"q\n")
            self.process.stdin.flush()
        except OSError:
            pass  # already exited

        def force():
            try:
                self.process.wait(15)
            except subprocess.TimeoutExpired:
                self.process.kill()
        threading.Thread(target=force, daemon=True).start()

    def _log(self):
        try:
            return self.log_path.read_text("utf-8", "replace").strip().splitlines()
        except OSError:
            return []

    def first_frame_time(self):
        """When the video starts, on the same clock as the sound."""
        for line in self._log():
            match = re.search(FIRST_FRAME, line)
            if match:
                return int(match[1]) * 1000 - self.clock_offset
        return self.launched

    def error(self):
        lines = [line for line in self._log() if not re.search(FIRST_FRAME, line)]
        return lines[-1] if lines else "ffmpeg gave no reason."


def build_soundtracks(segments, fps, work_dir):
    """One continuous raw file per sound source, exactly as long as the video."""
    tracks = []
    for number in range(len(segments[0].audio) if segments else 0):
        track = work_dir / f"sound{number}.pcm"
        with open(track, "wb") as target:
            video_frames = written = 0
            for segment in segments:
                capture = segment.audio[number]
                video_frames += segment.video_frames
                end = video_frames * AUDIO_RATE // fps
                skip = ((segment.first_frame_time() - capture.started)
                        * AUDIO_RATE // 1_000_000_000)
                append_audio(capture.path, skip, end - written, target)
                written = end
        tracks.append(track)
    return tracks


def join_segments(ffmpeg, work_dir, target, segments, fps):
    """Join the pieces without re-encoding and add the sound. The pieces are deleted only on success."""
    parts = [p for p in sorted(work_dir.glob("part*.mp4")) if p.stat().st_size]
    if not parts:
        raise RuntimeError("Nothing was recorded.")
    list_file = work_dir / "parts.txt"
    list_file.write_text("".join(f"file '{p.name}'\n" for p in parts), "utf-8")
    joined = work_dir / f"joined{target.suffix}"
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "concat",
               "-i", str(list_file)]
    tracks = build_soundtracks(segments, fps, work_dir)
    for track in tracks:
        command += ["-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "2", "-i", str(track)]
    command += ["-map", "0:v", "-c:v", "copy"]
    if len(tracks) == 1:
        command += ["-map", "1:a"]
    elif tracks:
        # Plain sum; the limiter only acts when both are loud at once.
        command += ["-filter_complex", "[1:a][2:a]amix=inputs=2:normalize=0,"
                    "alimiter=limit=0.98:level=disabled:latency=1[a]", "-map", "[a]"]
    if tracks:
        command += ["-c:a", "aac", "-b:a", "320k"]
    result = subprocess.run(
        [*command, str(joined)],
        stdin=subprocess.DEVNULL, capture_output=True,
        creationflags=subprocess.CREATE_NO_WINDOW)
    if result.returncode:
        reason = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{reason}\n\nThe recorded pieces are kept in:\n{work_dir}")
    os.replace(joined, target)
    shutil.rmtree(work_dir, ignore_errors=True)


# --------------------------------------------------------------- Screen overlays

class AreaSelector:
    """Dims every monitor and lets the user drag out a rectangle."""

    CLEAR = "#010203"  # this exact colour is rendered as a see-through hole

    def __init__(self, root, monitors, on_done):
        self.monitors, self.on_done = monitors, on_done
        self.left = min(m[0] for m in monitors)
        self.top = min(m[1] for m in monitors)
        width = max(m[0] + m[2] for m in monitors) - self.left
        height = max(m[1] + m[3] for m in monitors) - self.top
        self.start = self.area = None

        self.window = tk.Toplevel(root)
        self.window.overrideredirect(True)
        self.window.geometry(f"{width}x{height}+{self.left}+{self.top}")
        self.window.attributes("-topmost", True, "-alpha", 0.55,
                               "-transparentcolor", self.CLEAR)
        self.canvas = tk.Canvas(self.window, bg="black", cursor="crosshair",
                                highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        for x, y, w, h in monitors:
            self.canvas.create_text(
                x - self.left + w // 2, y - self.top + h // 2, tags="hint",
                text="Drag a box around the area to record\nEsc to cancel",
                justify="center", fill="white", font=("Segoe UI", 22))
        self.canvas.bind("<ButtonPress-1>", self.press)
        self.canvas.bind("<B1-Motion>", self.drag)
        self.canvas.bind("<ButtonRelease-1>", self.release)
        self.window.bind("<Escape>", lambda _e: self.finish(None))
        self.window.bind("<ButtonPress-3>", lambda _e: self.finish(None))
        self.window.update()
        self.window.focus_force()

    def press(self, event):
        self.start = (event.x_root, event.y_root)
        self.area = None
        self.canvas.delete("hint")

    def drag(self, event):
        if not self.start:
            return
        # Stay on the monitor where the drag began.
        mx, my, mw, mh = monitor_at(*self.start, self.monitors)
        x1, x2 = sorted((self.start[0], min(max(event.x_root, mx), mx + mw)))
        y1, y2 = sorted((self.start[1], min(max(event.y_root, my), my + mh)))
        self.area = even_area((x1, y1, x2 - x1, y2 - y1))
        x, y, w, h = self.area
        cx, cy = x - self.left, y - self.top
        self.canvas.delete("box")
        self.canvas.create_rectangle(cx - 2, cy - 2, cx + w + 1, cy + h + 1,
                                     outline="white", width=2, fill=self.CLEAR,
                                     tags="box")
        above = y - my > 34
        self.canvas.create_text(cx, cy - 8 if above else cy + h + 8,
                                anchor="sw" if above else "nw",
                                text=f"{w} × {h}", fill="white",
                                font=("Segoe UI", 14, "bold"), tags="box")

    def release(self, _event):
        if self.area and self.area[2] >= MIN_SIZE and self.area[3] >= MIN_SIZE:
            self.finish(self.area)
        else:  # a stray click: let them try again
            self.start = self.area = None
            self.canvas.delete("box")

    def finish(self, area):
        self.window.destroy()
        self.on_done(area)


class AreaBorder:
    """A thin frame just outside the recorded area."""

    def __init__(self, root, area, hidden):
        x, y, w, h = area
        t = 3
        self.sides = []
        for sw, sh, sx, sy in ((w + 2 * t, t, x - t, y - t), (w + 2 * t, t, x - t, y + h),
                               (t, h, x - t, y), (t, h, x + w, y)):
            side = tk.Toplevel(root, bg=RED)
            side.overrideredirect(True)
            side.geometry(f"{sw}x{sh}+{sx}+{sy}")
            side.attributes("-topmost", True)
            hide_from_capture(side, hidden)
            self.sides.append(side)

    def color(self, value):
        for side in self.sides:
            side.configure(bg=value)

    def close(self):
        for side in self.sides:
            side.destroy()


# ----------------------------------------------------------------- First-run setup

class Setup:
    """Shown when ffmpeg is missing: one button that downloads it."""

    INTRO = ("Screen Recorder uses ffmpeg, a free video tool, to make your videos. "
             "It isn't on this PC yet.")

    def __init__(self, root, on_ready):
        self.root, self.on_ready = root, on_ready
        self.events = queue.Queue()
        self.cancelled = threading.Event()
        self.worker = None
        root.title(APP_NAME)
        root.resizable(False, False)
        style = ttk.Style(root)
        style.configure(".", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI Semibold", 17))
        style.configure("Big.TButton", padding=(14, 8))
        self.box = ttk.Frame(root, padding=28)
        self.box.grid()
        ttk.Label(self.box, text="One quick download", style="Title.TLabel").grid(sticky="w")
        self.text = ttk.Label(self.box, text=self.INTRO, wraplength=420)
        self.text.grid(sticky="w", pady=(8, 20))
        self.bar = ttk.Progressbar(self.box, length=420, maximum=FFMPEG_SIZE)
        self.bar.grid(sticky="ew")
        self.detail = ttk.Label(self.box, foreground="#666666")
        self.detail.grid(sticky="w", pady=(6, 0))
        buttons = ttk.Frame(self.box)
        buttons.grid(sticky="ew", pady=(20, 0))
        self.button = ttk.Button(buttons, style="Big.TButton", command=self.press)
        self.button.pack(side="right")
        about = ttk.Label(buttons, text="What is ffmpeg?", foreground="#0a64c2",
                          cursor="hand2")
        about.bind("<Button-1>", lambda _e: webbrowser.open("https://ffmpeg.org/about.html"))
        about.pack(side="left")
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._offer()
        self._tick()

    def _offer(self, text=INTRO, button="Download ffmpeg"):
        self.worker = None
        self.text.configure(text=text)
        self.bar.configure(value=0)
        self.detail.configure(text=f"{FFMPEG_SIZE / 1e6:.0f} MB, from the official "
                                   "Windows build. Only needed once.")
        self.button.configure(text=button, state="normal")

    def press(self):
        if self.worker:
            self.cancelled.set()
            self.button.configure(state="disabled")
            return
        self.cancelled.clear()
        self.text.configure(text="Downloading ffmpeg. The recorder opens by itself when "
                                 "it's done.")
        self.detail.configure(text="Connecting…")
        self.button.configure(text="Cancel")
        self.worker = threading.Thread(target=self._work, daemon=True)
        self.worker.start()

    def _work(self):
        try:
            download_ffmpeg(lambda *news: self.events.put(news), self.cancelled)
            self.events.put(("done", None))
        except Cancelled:
            self.events.put(("cancelled", None))
        except Exception as error:  # whatever went wrong, offer another try
            self.events.put(("failed", getattr(error, "reason", None) or error))

    def _tick(self):
        kind = value = None
        while not self.events.empty():
            kind, value = self.events.get()
        if kind == "downloading":
            self.bar.configure(value=value)
            self.detail.configure(text=f"{value / 1e6:.0f} of {FFMPEG_SIZE / 1e6:.0f} MB")
        elif kind == "unpacking":
            self.bar.configure(value=FFMPEG_SIZE)
            self.detail.configure(text="Unpacking…")
        elif kind == "cancelled":
            self._offer()
        elif kind == "failed":
            self._offer("The download didn't finish. Check your internet connection and "
                        "try again.", "Try again")
            self.detail.configure(text=str(value)[:90])
        elif kind == "done":
            self.box.destroy()
            self.on_ready()
            return
        self.root.after(50, self._tick)

    def close(self):
        self.cancelled.set()
        self.root.withdraw()
        if self.worker:
            self.worker.join(5)  # lets it delete the partial download
        self.root.destroy()


# ------------------------------------------------------------------ Main window

class App:
    def __init__(self, root, ffmpeg, settings_file=SETTINGS_FILE, hide_window=True):
        self.root, self.ffmpeg = root, ffmpeg
        self.settings_file, self.hide_window = settings_file, hide_window
        self.events = queue.Queue()
        self.state = "idle"  # idle, starting, recording, pausing, paused, saving
        self.segment = self.border = self.session = None
        self.finished_us = 0
        self.closing = False
        self.last_file = None
        self.use_nvenc = self.use_ddagrab = False
        self.probe = threading.Thread(target=self._probe, daemon=True)
        self.probe.start()
        self.hotkeys = Hotkeys(self.events)
        self.capturing = None  # name of the hotkey being changed
        self.selecting = False

        saved = self._load_settings()
        self.area = saved.get("area")
        self.mode = tk.StringVar(value=saved.get("mode", "full"))
        self.folder = tk.StringVar(value=saved.get("folder", str(DEFAULT_FOLDER)))
        self.quality = tk.StringVar(value=saved.get("quality", HIGH))
        self.fps = tk.StringVar(value=saved.get("fps", "60"))
        self.pc_sound = tk.BooleanVar(value=saved.get("pc_sound", True))
        self.mic = tk.StringVar(value=saved.get("mic", NO_MIC))
        self.keys = {name: saved.get(name, default)
                     for name, default in DEFAULT_HOTKEYS.items()}
        self.clock = tk.StringVar(value="00:00:00")
        self.status = tk.StringVar(value="Ready")
        self._build()
        self._refresh()
        self._apply_hotkeys()
        root.bind("<KeyPress>", self._key_pressed)
        root.bind("<FocusOut>", self._focus_lost)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self._tick()

    def _probe(self):
        self.use_nvenc = ffmpeg_can(
            self.ffmpeg, "-f", "lavfi", "-i", "color=s=640x360:r=30",
            "-frames:v", "3", "-c:v", "h264_nvenc")
        self.use_ddagrab = ffmpeg_can(
            self.ffmpeg, "-filter_complex",
            "ddagrab=output_idx=0,hwdownload,format=bgra", "-frames:v", "1")

    def _load_settings(self):
        """Saved settings, dropping anything that is not usable."""
        try:
            data = json.loads(self.settings_file.read_text("utf-8"))
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        area = data.get("area")
        valid = {
            "area": isinstance(area, list) and len(area) == 4
            and all(isinstance(n, int) for n in area),
            "mode": data.get("mode") in ("full", "area"),
            "folder": isinstance(data.get("folder"), str),
            "quality": data.get("quality") in (HIGH, LOSSLESS),
            "fps": data.get("fps") in FRAME_RATES,
            "pc_sound": isinstance(data.get("pc_sound"), bool),
            "mic": isinstance(data.get("mic"), str),
        }
        for name in DEFAULT_HOTKEYS:
            key = data.get(name)
            valid[name] = (isinstance(key, list) and len(key) == 2
                           and all(isinstance(n, int) and 0 <= n < 256 for n in key))
        return {key: data[key] for key, ok in valid.items() if ok}

    def _save_settings(self):
        data = {"area": self.area, "mode": self.mode.get(), "fps": self.fps.get(),
                "folder": self.folder.get(), "quality": self.quality.get(),
                "pc_sound": self.pc_sound.get(), "mic": self.mic.get(),
                **self.keys}
        try:
            self.settings_file.parent.mkdir(parents=True, exist_ok=True)
            self.settings_file.write_text(json.dumps(data, indent=2), "utf-8")
        except OSError:
            pass  # losing preferences should never block a recording

    def _build(self):
        root = self.root
        root.title(APP_NAME)
        root.resizable(False, False)
        style = ttk.Style(root)
        style.configure(".", font=("Segoe UI", 10))
        style.configure("Clock.TLabel", font=("Segoe UI Semibold", 26))
        style.configure("Big.TButton", padding=(12, 8))

        box = ttk.Frame(root, padding=18)
        box.grid()
        box.columnconfigure(1, weight=1)

        def label(row, text):
            ttk.Label(box, text=text).grid(row=row, column=0, sticky="w",
                                           padx=(0, 14), pady=6)

        label(0, "Record")
        area_row = ttk.Frame(box)
        area_row.grid(row=0, column=1, sticky="ew")
        self.full_radio = ttk.Radiobutton(area_row, text="Full screen", value="full",
                                          variable=self.mode, command=self._refresh)
        self.area_radio = ttk.Radiobutton(area_row, value="area", variable=self.mode,
                                          command=self._area_chosen)
        self.select_button = ttk.Button(area_row, text="Select area…",
                                        command=self.select_area)
        self.full_radio.pack(side="left")
        self.area_radio.pack(side="left", padx=(14, 0))
        self.select_button.pack(side="right", padx=(14, 0))

        label(1, "Save to")
        folder_row = ttk.Frame(box)
        folder_row.grid(row=1, column=1, sticky="ew")
        self.folder_entry = ttk.Entry(folder_row, textvariable=self.folder, width=42)
        self.folder_entry.pack(side="left", fill="x", expand=True)
        self.browse_button = ttk.Button(folder_row, text="Browse…", command=self.browse)
        self.browse_button.pack(side="right", padx=(8, 0))

        label(2, "Quality")
        quality_row = ttk.Frame(box)
        quality_row.grid(row=2, column=1, sticky="ew")
        self.quality_box = ttk.Combobox(quality_row, textvariable=self.quality, width=28,
                                        values=(HIGH, LOSSLESS), state="readonly")
        self.quality_box.pack(side="left")
        self.fps_box = ttk.Combobox(quality_row, textvariable=self.fps, width=5,
                                    values=FRAME_RATES, state="readonly")
        self.fps_box.pack(side="left", padx=(14, 6))
        ttk.Label(quality_row, text="fps").pack(side="left")

        label(3, "Sound")
        sound_row = ttk.Frame(box)
        sound_row.grid(row=3, column=1, sticky="ew")
        self.pc_check = ttk.Checkbutton(sound_row, text="PC sound", variable=self.pc_sound)
        self.pc_check.pack(side="left")
        ttk.Label(sound_row, text="Microphone").pack(side="left", padx=(18, 6))
        self.mic_box = ttk.Combobox(sound_row, textvariable=self.mic, state="readonly")
        self.mic_box.configure(postcommand=lambda: self.mic_box.configure(
            values=(NO_MIC, *list_microphones())))
        self.mic_box.pack(side="left", fill="x", expand=True)

        label(4, "Hotkeys")
        hotkey_row = ttk.Frame(box)
        hotkey_row.grid(row=4, column=1, sticky="ew")
        self.hotkey_buttons = {}
        for name, text in (("record", "Start / stop"), ("pause", "Pause / resume")):
            ttk.Label(hotkey_row, text=text).pack(side="left", padx=(0, 6))
            button = ttk.Button(hotkey_row, width=16, takefocus=False,
                                command=lambda name=name: self._change_hotkey(name))
            button.pack(side="left", padx=(0, 14))
            self.hotkey_buttons[name] = button

        ttk.Separator(box).grid(row=5, column=0, columnspan=2, sticky="ew", pady=14)

        control = ttk.Frame(box)
        control.grid(row=6, column=0, columnspan=2, sticky="ew")
        ttk.Label(control, textvariable=self.clock, style="Clock.TLabel").pack(side="left")
        self.pause_button = ttk.Button(control, text="Pause", style="Big.TButton",
                                       command=self.toggle_pause)
        self.record_button = ttk.Button(control, text="Start recording",
                                        style="Big.TButton", command=self.toggle_record)
        self.pause_button.pack(side="right", padx=(8, 0))
        self.record_button.pack(side="right")

        footer = ttk.Frame(box)
        footer.grid(row=7, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self.dot = tk.Label(footer, text="●", font=("Segoe UI", 11), fg="#9a9a9a")
        self.dot.pack(side="left")
        ttk.Label(footer, textvariable=self.status, wraplength=390).pack(side="left", padx=6)
        self.open_button = ttk.Button(footer, text="Open folder", command=self.open_folder)
        self.open_button.pack(side="right")

    # ---- settings

    def _refresh(self):
        """Bring every control in line with the current state."""
        idle = self.state == "idle"
        size = f" ({self.area[2]} × {self.area[3]})" if self.area else ""
        self.area_radio.configure(text="Selected area" + size)
        for widget in (self.full_radio, self.area_radio, self.select_button,
                       self.folder_entry, self.browse_button, self.pc_check):
            widget.configure(state="normal" if idle else "disabled")
        for widget in (self.quality_box, self.fps_box, self.mic_box):
            widget.configure(state="readonly" if idle else "disabled")
        for name, button in self.hotkey_buttons.items():
            button.configure(state="normal" if idle else "disabled",
                             text="Press keys…" if self.capturing == name
                             else hotkey_text(self.keys[name]))
        self.record_button.configure(
            text="Start recording" if idle else "Stop",
            state="normal" if self.state in ("idle", "recording", "paused") else "disabled")
        self.pause_button.configure(
            text="Resume" if self.state == "paused" else "Pause",
            state="normal" if self.state in ("recording", "paused") else "disabled")
        color = {"recording": RED, "paused": AMBER}.get(self.state, "#9a9a9a")
        self.dot.configure(fg=color)
        if self.border:
            self.border.color(RED if self.state == "recording" else AMBER)

    def _set_state(self, state, status):
        self.state = state
        self.status.set(status)
        if state == "saving" and not self.closing:
            self.root.deiconify()
            self.root.lift()
        self._refresh()

    def _apply_hotkeys(self):
        refused = self.hotkeys.set(self.keys)
        if refused:
            names = " and ".join(hotkey_text(self.keys[name]) for name in refused)
            self.status.set(f"{names} is in use by another app. Pick a different hotkey.")
        return refused

    def _focus_lost(self, event):
        if self.capturing and event.widget is self.root:
            self._end_capture()

    def _change_hotkey(self, name):
        if self.capturing:  # a second click cancels
            self._end_capture()
            return
        self.hotkeys.set({})  # so that pressing a current hotkey doesn't trigger it
        self.capturing = name
        self.root.focus_set()
        self._refresh()
        self.status.set("Press the new hotkey, or Esc to cancel. If nothing "
                        "happens, another app is using that one.")

    def _key_pressed(self, event):
        if not self.capturing or event.keycode in MODIFIER_KEYS:
            return None
        name, old = self.capturing, self.keys[self.capturing]
        new = [held_modifiers(), event.keycode]
        if event.keycode == 0x1B:  # Esc
            new = old
        elif new[1] not in STANDALONE_KEYS and not new[0] & ~MOD_SHIFT:
            self.status.set("Add Ctrl, Alt or Win, or use a function key on its own.")
            return "break"
        elif any(new == key for other, key in self.keys.items() if other != name):
            self.status.set(f"{hotkey_text(new)} is already the other hotkey.")
            return "break"
        self._end_capture(new)
        return "break"

    def _end_capture(self, new=None):
        name, self.capturing = self.capturing, None
        old = self.keys[name]
        self.keys[name] = new or old
        self.status.set("Ready")
        if self._apply_hotkeys() and self.keys[name] != old:
            self.keys[name] = old
            self.hotkeys.set(self.keys)
        self._save_settings()
        self._refresh()

    def _hotkey(self, name):
        if self.capturing or self.selecting:
            return
        if name == "record":
            self.toggle_record()
        else:
            self.toggle_pause()

    def _area_chosen(self):
        self._refresh()
        if not self.area:
            self.select_area()

    def select_area(self):
        self.selecting = True
        self.root.withdraw()
        self.root.after(150, lambda: AreaSelector(self.root, list_monitors(), self._selected))

    def _selected(self, area):
        self.selecting = False
        self.root.deiconify()
        self.root.lift()
        if area:
            self.area = list(area)
        self.mode.set("area" if self.area and (area or self.mode.get() == "area") else "full")
        self._refresh()

    def browse(self):
        start = self.folder.get()
        chosen = filedialog.askdirectory(parent=self.root, title="Save recordings to",
                                         initialdir=start if os.path.isdir(start) else None)
        if chosen:
            self.folder.set(os.path.normpath(chosen))

    def open_folder(self):
        if self.last_file and self.last_file.exists():
            subprocess.Popen(f'explorer /select,"{self.last_file}"')
        elif os.path.isdir(self.folder.get()):
            os.startfile(self.folder.get())
        else:
            self.status.set("That folder is created when you first record.")

    # ---- recording

    def toggle_record(self):
        if self.state == "idle":
            self.start()
        elif self.state == "recording":
            self._set_state("saving", "Saving…")
            self.segment.stop()
        elif self.state == "paused":
            self._save()

    def toggle_pause(self):
        if self.state == "recording":
            self._set_state("pausing", "Pausing…")
            self.segment.stop()
        elif self.state == "paused":
            self._start_segment()

    def _target_area(self, monitors):
        if self.mode.get() == "full":
            cx = self.root.winfo_rootx() + self.root.winfo_width() // 2
            cy = self.root.winfo_rooty() + self.root.winfo_height() // 2
            return even_area(monitor_at(cx, cy, monitors))
        if self.area:
            x, y, w, h = self.area
            for mx, my, mw, mh in monitors:
                if (mx <= x and my <= y and x + w <= mx + mw and y + h <= my + mh
                        and w >= MIN_SIZE and h >= MIN_SIZE):
                    return even_area(self.area)
        return None

    def start(self):
        if self.capturing:
            self._end_capture()
        monitors = list_monitors()
        area = self._target_area(monitors)
        if not area:
            messagebox.showinfo(APP_NAME, "Select the area to record first.", parent=self.root)
            return
        sources = [("PC sound", None)] if self.pc_sound.get() else []
        mic = self.mic.get()
        if mic != NO_MIC:
            mic_id = list_microphones().get(mic)
            if not mic_id:
                messagebox.showinfo(APP_NAME, f"{mic} isn't connected.\n\nChoose another "
                                    "microphone, or Off.", parent=self.root)
                return
            sources.append(("Microphone", mic_id))
        stamp = time.strftime("%Y-%m-%d %H-%M-%S")
        text = self.folder.get().strip()
        folder = Path(text)
        work_dir = folder / f".recording {stamp}"
        try:
            if not folder.is_absolute():
                raise OSError("Enter a full path, such as C:\\Videos.")
            work_dir.mkdir(parents=True)
        except OSError as error:
            messagebox.showerror(APP_NAME, f"Can't save to that folder.\n\n{error}",
                                 parent=self.root)
            return
        self.probe.join()
        self._save_settings()
        lossless = self.quality.get() == LOSSLESS
        self.session = {
            "area": area, "fps": int(self.fps.get()),
            "lossless": lossless, "work_dir": work_dir, "count": 0, "warning": None,
            # ddagrab numbers monitors differently from Windows, so only trust it
            # when there is just one.
            "ddagrab": self.use_ddagrab and len(monitors) == 1,
            "sources": sources, "segments": [],
            "target": folder / f"Recording {stamp}.mp4"}
        self.finished_us = 0
        self.clock.set("00:00:00")
        self.root.attributes("-topmost", True)
        if self.hide_window:
            hide_from_capture(self.root, True)
        if self.mode.get() == "area":
            self.border = AreaBorder(self.root, area, self.hide_window)
        self.root.iconify()  # out of the way until the recording ends
        self._start_segment()

    def _start_segment(self):
        s = self.session
        s["count"] += 1
        name = f"part{s['count']:04d}"
        command = capture_command(self.ffmpeg, s["area"], s["ddagrab"], s["fps"],
                                  s["lossless"], self.use_nvenc,
                                  s["work_dir"] / f"{name}.mp4")
        audio = []
        try:
            for number, (label, mic_id) in enumerate(s["sources"]):
                audio.append(AudioCapture(s["work_dir"] / f"{name}.{number}.pcm",
                                          label, mic_id))
            self.segment = Segment(command, s["work_dir"] / f"{name}.log",
                                   self.events, audio)
        except OSError as error:
            for capture in audio:
                capture.stop()
            self.segment = None
            s["warning"] = f"Couldn't start ffmpeg: {error}"
            self._save()
            return
        self._set_state("starting", "Starting…")

    def _segment_ended(self, segment):
        self.finished_us += segment.recorded_us
        self.session["segments"].append(segment)
        for capture in segment.audio:
            if capture.problem:
                self.session["warning"] = capture.problem
        self.segment = None
        if self.state == "pausing":
            if self.closing:
                self._save()
            else:
                self._set_state("paused", "Paused")
            return
        if self.state != "saving":  # ffmpeg quit by itself
            self.session["warning"] = f"Recording stopped early: {segment.error()}"
        self._save()

    def _save(self):
        self._set_state("saving", "Saving…")
        s = self.session

        def work():
            try:
                join_segments(self.ffmpeg, s["work_dir"], s["target"],
                              s["segments"], s["fps"])
                self.events.put(("saved", None))
            except (OSError, RuntimeError) as error:
                self.events.put(("saved", str(error)))
        threading.Thread(target=work, daemon=True).start()

    def _saved(self, error):
        s, self.session = self.session, None
        if self.border:
            self.border.close()
            self.border = None
        self.root.attributes("-topmost", False)
        hide_from_capture(self.root, False)
        if error:
            self._set_state("idle", "Recording was not saved.")
        else:
            self.last_file = s["target"]
            size = self.last_file.stat().st_size / 1e6
            self._set_state("idle", f"Saved {self.last_file.name} ({size:.1f} MB)")
        problems = "\n\n".join(p for p in (s["warning"], error) if p)
        if problems:
            messagebox.showwarning(APP_NAME, problems, parent=self.root)
        if self.closing:
            self.root.destroy()

    def _tick(self):
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                break
            if kind == "segment_ended":
                self._segment_ended(value)
            elif kind == "hotkey":
                self._hotkey(value)
            else:
                self._saved(value)
                if self.closing:
                    return
        current = self.segment.recorded_us if self.segment else 0
        if self.state == "starting" and current:
            self._set_state("recording", "Recording")
            if self.closing:
                self.toggle_record()
        if self.state != "idle":
            seconds = (self.finished_us + current) // 1_000_000
            self.clock.set(f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}")
        self.root.after(50, self._tick)

    def close(self):
        """Closing mid-recording saves it first."""
        if self.state == "idle":
            self._save_settings()
            self.root.destroy()
            return
        self.closing = True
        if self.state in ("recording", "paused"):
            self.toggle_record()


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    if ICON.exists():
        root.iconbitmap(default=str(ICON))
    if find_ffmpeg():
        App(root, find_ffmpeg())
    else:
        Setup(root, lambda: App(root, find_ffmpeg()))
    root.mainloop()


if __name__ == "__main__":
    main()
