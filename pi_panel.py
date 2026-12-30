"""Full-screen push-to-talk panel for the Pi's USB audio and local Whisper."""
import fcntl
from contextlib import closing
from datetime import date
from io import BytesIO
import json
import math
import os
from pathlib import Path
import queue
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from urllib import error, request
import wave

from PIL import Image, ImageDraw, ImageFilter


INSTALL = Path(__file__).resolve().parent
WHISPER = Path.home() / "whisper.cpp"
MAC = "http://127.0.0.1:47631"
FONT = "Droid Sans Fallback"
BG, CARD, BORDER = "#b8dced", "#fffefa", "#bdcfd3"
INK, MUTED, TEAL = "#183346", "#405f70", "#087758"
GOLD, ORANGE = "#ffcd67", "#ed813d"
HOME_KEYS = (
    ("mic", 22, 80, 260, 280),
    ("camera", 296, 80, 234, 133),
    ("plus", 544, 80, 234, 133),
    ("timer", 296, 227, 234, 133),
    ("plan", 544, 227, 234, 133),
)
DRAFT_STATUS = {
    "new_draft": "已请 Mac 打开 Codex 新对话。",
    "not_running": "已复制到 Mac。请打开所选应用，再试一次。",
    "not_frontmost": "已复制到 Mac。切到所选应用的输入框后可再试。",
    "no_composer": "已复制到 Mac。请点所选应用的消息输入框后再试。",
    "multiline_focus": "已复制到 Mac。多行草稿需要确认消息输入框。",
    "permission": "已复制到 Mac。自动粘贴需要 Mac 辅助功能权限。",
    "unconfirmed": "已向所选应用粘贴，请在 Mac 核对草稿。",
    "unavailable": "Mac 未找到可打开草稿的 Codex，请打开后重试。",
}



def open_plans():
    db = sqlite3.connect(INSTALL / "plans.sqlite3", timeout=1)
    db.execute("""CREATE TABLE IF NOT EXISTS tasks (
        id INTEGER PRIMARY KEY, day TEXT, title TEXT, done INTEGER DEFAULT 0,
        UNIQUE(day, title))""")
    return db


def add_plan(day, lines):
    titles = [line.strip() for line in lines if line.strip()]
    if not titles or any(len(title) > 54 for title in titles):
        raise ValueError("请每行写一项计划，每项 1 至 54 个字。")
    with closing(open_plans()) as db, db:
        db.executemany("INSERT OR IGNORE INTO tasks(day, title) VALUES (?, ?)",
                       [(day, title) for title in titles])
        return db.total_changes


def mac_request(path, payload=None):
    try:
        key = (INSTALL / "bridge.key").read_text().strip()
        photo = isinstance(payload, bytes)
        data = payload if photo else (json.dumps(payload, ensure_ascii=False).encode() if payload else None)
        headers = {"Authorization": "Bearer " + key,
                   "Content-Type": "image/jpeg" if photo else "application/json"}
        message = request.Request(MAC + path, data=data, headers=headers)
        with request.urlopen(message, timeout=6) as response:
            return json.load(response)
    except error.HTTPError as exc:
        with exc:
            raise RuntimeError(json.load(exc)["error"]) from None
    except (OSError, TimeoutError):
        raise RuntimeError("连不到 Mac，请检查 SSH 连接后重试。") from None


class CameraPreview:
    def __init__(self):
        self.started = time.monotonic()
        self.latest = None
        self.process = subprocess.Popen(
            ["/usr/bin/rpicam-vid", "-n", "-t", "0", "--width", "1600", "--height", "1200",
             "--codec", "mjpeg", "--framerate", "10", "--quality", "88", "--flush", "-o", "-"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        )
        threading.Thread(target=self.read_frames, daemon=True).start()

    def read_frames(self):
        pending = bytearray()
        start_marker = bytes.fromhex("ffd8")
        end_marker = bytes.fromhex("ffd9")
        with self.process.stdout as stream:
            while chunk := stream.read1(65536):
                pending.extend(chunk)
                while pending:
                    start = pending.find(start_marker)
                    if start < 0:
                        # The next chunk may start in the middle of the marker.
                        del pending[:-1]
                        break
                    end = pending.find(end_marker, start+2)
                    if end < 0:
                        del pending[:start]
                        if len(pending) > 8 * 1024 * 1024:
                            pending.clear()
                        break
                    end += 2
                    # Only the newest frame is needed. Do not queue video or write it to disk.
                    self.latest = time.monotonic(), bytes(pending[start:end])
                    del pending[:end]

    def stop(self):
        if self.process.poll() is None:
            self.process.terminate()


def transcribe(directory, pcm, finishing=None):
    preview = finishing is not None
    filename = directory / ("preview" if preview else "final")
    # Pad 300 ms before speech and 200 ms after it for words at the boundaries.
    pcm = bytes(9600) + pcm + bytes(6400)
    with wave.open(str(filename.with_suffix(".wav")), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm[:len(pcm) // 2 * 2])
    # 16 kHz mono PCM holds 640 bytes per Whisper audio-context frame.
    frames = (len(pcm) + 639) // 640
    context = min(1500, max(256 if preview else 384, ((frames + 120 + 127) // 128) * 128))
    model = WHISPER / "models/ggml-small-q5_1.bin"
    use_small = not preview and model.is_file()
    if not use_small:
        model = WHISPER / "models/ggml-base.bin"
    command = [
        str(WHISPER / "build/bin/whisper-cli"), "-m", str(model),
        "-f", str(filename.with_suffix(".wav")), "-l", "zh", "-t", "4", "-nt", "-np",
        "-ac", str(context),
        "-otxt", "-of", str(filename), "--prompt", "简体中文，保留英文原名。Codex、ChatGPT、OpenAI、Antigravity、GitHub、Python、Whisper、Mac、SSH、API。",
    ]
    if preview or use_small:
        command.extend(["-bs", "1", "-bo", "1"])
    if preview:
        with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
            deadline = time.monotonic() + 12
            while child.poll() is None:
                if finishing.wait(0.06) or time.monotonic() >= deadline:
                    child.kill()
                    return ""
            if child.returncode:
                return ""
    else:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=45, check=True)
    return filename.with_suffix(".txt").read_text().strip()


def volume(pcm):
    samples = memoryview(pcm)[:len(pcm) // 2 * 2].cast("h")
    return (sum(sample * sample for sample in samples) / len(samples)) ** 0.5 if samples else 0


class Capture:
    def __init__(self, results):
        self.results = results
        self.temp = tempfile.TemporaryDirectory(prefix="pi-voice-")
        self.directory = Path(self.temp.name)
        self.raw = self.directory / "audio.pcm"
        self.started = time.monotonic()
        self.quit = threading.Event()
        self.finishing = threading.Event()
        try:
            self.process = subprocess.Popen([
                "arecord", "-q", "-D", os.environ.get("PI_VOICE_AUDIO_DEVICE", "default"), "-t", "raw",
                "-f", "S16_LE", "-c", "1", "-r", "16000",
                "--period-time=20000", "--buffer-time=100000", "-d", "30", str(self.raw),
            ], stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            self.temp.cleanup()
            raise
        threading.Thread(target=self.run, daemon=True).start()

    def stop(self):
        self.finishing.set()
        try:
            if self.process.poll() is None:
                self.process.send_signal(signal.SIGINT)
        except ProcessLookupError:
            pass

    def cancel(self):
        self.quit.set()
        self.stop()

    def level(self):
        try:
            with self.raw.open("rb") as file:
                file.seek(max(0, self.raw.stat().st_size - 3200))
                samples = file.read(3200)
            return min(1, volume(samples) / 3500) if samples else None
        except OSError:
            return None

    def run(self):
        try:
            next_preview = 41600  # First preview starts after 1.3 seconds of audio.
            while self.process.poll() is None and not self.finishing.wait(0.08):
                if not self.raw.exists() or self.raw.stat().st_size < next_preview:
                    continue
                pcm = self.raw.read_bytes()
                next_preview = len(pcm) + 48000
                if volume(pcm) < 30:
                    continue
                try:
                    text = transcribe(self.directory, pcm, finishing=self.finishing)
                except (OSError, subprocess.SubprocessError):
                    continue
                if text:
                    self.results.put(("preview", self, text))
            if self.quit.is_set():
                return
            self.process.wait(timeout=2)
            pcm = self.raw.read_bytes() if self.raw.exists() else b""
            if len(pcm) < 12800:
                raise ValueError("录音太短，再按住说一遍。")
            if volume(pcm) < 30:
                raise ValueError("录音里没有检测到声音，请靠近麦克风试一下。")
            text = transcribe(self.directory, pcm)
            self.results.put(("final", self, text))
        except (OSError, subprocess.SubprocessError):
            self.results.put(("error", self, "转写失败，请重录。"))
        except ValueError as exc:
            self.results.put(("error", self, str(exc)))
        finally:
            self.stop()
            self.temp.cleanup()


def scaled_image(canvas, image):
    image = image.resize((image.width//2, image.height//2), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, "PNG", compress_level=1)
    return tk.PhotoImage(master=canvas, data=data.getvalue(), format="PNG")

def gradient(w, h, top, bottom):
    strip = Image.new("RGB", (1, 2))
    strip.putdata([top, bottom])
    return strip.resize((w, h), Image.Resampling.BILINEAR)

def panel_art(canvas):
    """Render the lake and key symbols once, at double resolution."""
    sky = gradient(1600, 960, (184, 220, 237), (255, 233, 195))
    draw = ImageDraw.Draw(sky)
    draw.ellipse((1100, 731, 1244, 875), "#ff9060")
    for x, y, w in ((875, 790, 149), (948, 777, 45), (1206, 767, 123), (1280, 755, 56)):
        draw.rounded_rectangle((x, y, x+w, y+5), 3, "#fff4d7")
    for x, y, w in ((733, 781, 17), (784, 761, 11), (827, 780, 8)):
        draw.line((x-w, y-4, x-5, y-2, x, y+3, x+6, y-3, x+w, y-6), INK, 3)
    # Distant ridges and the light on the lake.
    draw.polygon([(0, 734), (138, 796), (183, 778), (352, 829), (469, 801), (571, 820),
                  (620, 816), (797, 851), (951, 819), (1013, 830), (1090, 816), (1175, 842),
                  (1340, 782), (1382, 791), (1600, 725), (1600, 900), (0, 900)], "#aabac7")
    draw.polygon([(0, 764), (155, 815), (235, 809), (364, 845), (518, 828), (698, 869),
                  (893, 843), (954, 849), (1062, 832), (1196, 865), (1410, 791), (1600, 768),
                  (1600, 900), (0, 900)], "#7195a9")
    draw.rectangle((0, 863, 1600, 960), "#92c1c9")
    for y, w in ((863, 128), (871, 85), (881, 103), (892, 53), (903, 91), (918, 39), (934, 62), (949, 26)):
        draw.rounded_rectangle((1173-w, y, 1173+w//2, y+4), 2, "#ffe3ac")
    for x, y, w in ((602, 911, 146), (867, 899, 56), (908, 932, 123), (537, 942, 150),
                    (1266, 903, 105), (1194, 921, 44), (685, 884, 83), (767, 922, 48)):
        draw.line((x, y, x+w, y), "#cfdfd4", 3)
    for x, y, s in ((831, 901, 46), (937, 884, 23)):
        draw.polygon([(x-s//2, y), (x+s//2, y), (x+s//3, y+6), (x-s//3, y+6)], INK)
        draw.polygon([(x, y-s), (x, y-4), (x-s//2, y-4)], "#fff7e1")
        draw.polygon([(x+4, y-s+10), (x+4, y-4), (x+s//3, y-4)], "#ed7047")
    for side, start, length in ((1, 0, 660), (-1, 1600, 394)):
        for offset, color in ((0, "#417d89"), (54, "#245568")):
            points = []
            for i in range(0, length-offset*3, 4):
                x = start+side*i
                y = int(800+offset+117*(i/length)**.75 + 5*math.sin(i/37))
                points.append((x, y))
                if i % 12 == 0:
                    h = int((1-i/(length-offset*3))*(52+31*math.sin(i*12)+17*math.cos(i*3)))
                    draw.polygon([(x-h//4, y+3), (x, y-h), (x+h//4, y+3)], color)
            draw.polygon(points+[(x, y+3), (start, y+3)], color)
    draw.polygon([(0, 875), (166, 901), (273, 949), (525, 960), (0, 960)], INK)
    draw.polygon([(1600, 841), (1490, 903), (1428, 917), (1370, 960), (1600, 960)], INK)

    icons = {}
    for name in ("mic", "camera", "plus", "timer", "plan", "exit"):
        icon = Image.new("RGBA", (440, 310))
        d = ImageDraw.Draw(icon)
        cx = icon.width // 2
        if name == "mic":
            for sign in (-1, 1):
                for i, a in enumerate((14, 33, 51, 26, 39, 16, 8)):
                    bx = cx+sign*(86+i*20)
                    d.rounded_rectangle((bx-5, 218-a, bx+5, 218+a), 5, "#a76424")
            d.rounded_rectangle((cx-37, 132, cx+37, 249), 37, INK)
            for dy in (161, 181, 201):
                d.rounded_rectangle((cx-19, dy, cx+19, dy+6), 3, "#ffdb82")
            d.arc((cx-60, 154, cx+60, 274), 0, 180, INK, 11)
            d.line((cx, 271, cx, 301), INK, 12)
            d.rounded_rectangle((cx-33, 294, cx+33, 305), 5, INK)
        elif name == "camera":
            d.rounded_rectangle((cx-28, 40, cx+28, 74), 10, INK)
            d.rounded_rectangle((cx-60, 53, cx+60, 134), 17, INK)
            d.ellipse((cx-32, 61, cx+32, 125), "#f7fcff")
            d.ellipse((cx-25, 68, cx+25, 118), "#3585c4")
            d.ellipse((cx-13, 80, cx+13, 106), INK)
            d.ellipse((cx-12, 77, cx-2, 87), "white")
            d.ellipse((cx+39, 65, cx+47, 73), "#ffb448")
        elif name == "plus":
            d.rounded_rectangle((cx-55, 38, cx+55, 122), 26, INK)
            d.polygon([(cx-31, 116), (cx-31, 142), (cx+4, 116)], INK)
            d.rounded_rectangle((cx-26, 75, cx+26, 86), 5, "#ffc458")
            d.rounded_rectangle((cx-5, 54, cx+6, 106), 5, "#ffc458")
        elif name == "timer":
            d.rounded_rectangle((cx-17, 32, cx+17, 43), 5, INK)
            d.line((cx, 40, cx, 54), INK, 10)
            d.line((cx+30, 62, cx+42, 50), INK, 12)
            d.ellipse((cx-46, 47, cx+46, 139), INK)
            d.ellipse((cx-36, 57, cx+36, 129), "#fff6dc")
            d.pieslice((cx-31, 62, cx+31, 124), -90, 30, "#ff8054")
            d.line((cx, 68, cx, 93, cx+18, 104), INK, 6)
            d.ellipse((cx-5, 88, cx+5, 98), INK)
        elif name == "plan":
            d.rounded_rectangle((cx-44, 42, cx+44, 139), 13, INK)
            d.rounded_rectangle((cx-34, 52, cx+34, 129), 5, "#eafff6")
            d.rounded_rectangle((cx-21, 33, cx+21, 62), 8, INK)
            d.line((cx-21, 91, cx-6, 106, cx+23, 77), "#14856e", 10, joint="curve")
        elif name == "exit":
            d.line((37, 35, 57, 55), INK, 5)
            d.line((37, 55, 57, 35), INK, 5)
        icons[name] = scaled_image(canvas, icon.crop(icon.getbbox()))
    return scaled_image(canvas, sky), icons


def key_images(canvas, w, h, depth, radius, gold):
    """Cache the stationary shadow separately so the face can move on press."""
    radius *= 2
    base = Image.new("RGBA", (2*w+64, 2*h+64))
    ImageDraw.Draw(base).rounded_rectangle((32, 46, 2*w+32, 2*h+41), radius, (52, 70, 91, 90))
    base = base.filter(ImageFilter.GaussianBlur(9))
    ImageDraw.Draw(base).rounded_rectangle((32, 38, 2*w+31, 2*h+31), radius,
                                          "#c88232" if gold else "#9eaeb4")
    width, height = w*2, (h-depth)*2
    key = (gradient(width, height, (255, 224, 129), (255, 184, 71)) if gold else
           gradient(width, height, (255, 255, 254), (238, 241, 239)))
    mask = Image.new("L", key.size)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, width-1, height-1), radius, 255)
    key.putalpha(mask)
    ImageDraw.Draw(key).rounded_rectangle((1, 1, width-2, height-2), radius,
                                         outline="#ffecad" if gold else "white", width=3)
    return scaled_image(canvas, base), scaled_image(canvas, key)


class Panel:
    def __init__(self, root):
        self.root = root
        self.canvas = tk.Canvas(root, width=800, height=480, bg=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.hits = []
        self.key_faces = {}
        self.cap_images = {}
        self.cards = {}
        self.backdrop, self.icons = panel_art(self.canvas)
        self.results = queue.Queue()
        self.capture = None
        self.action = None
        self.state = "home"
        self.connected = "正在连接"
        self.draft = None
        self.prefix = ""
        self.previous_draft = ""
        self.target = "codex"
        self.targets = {"codex": "Codex"}
        self.destination_menu = None
        self.countdown = True
        self.minutes = 30
        self.elapsed = 0
        self.started = None
        self.finished = False
        self.plan_db = open_plans()
        self.plan_page = 0
        self.photo = None
        self.photo_preview = None
        self.camera = None
        self.camera_closing = None
        self.photo_deadline = None
        self.photo_frame_seen = None
        self.photo_seconds = None
        self.photo_target = "downloads"
        root.title("语音面板")
        root.geometry("800x480")
        root.configure(bg=BG)
        root.after(180, lambda: root.attributes("-fullscreen", True))
        self.canvas.bind("<ButtonPress-1>", self.press)
        root.bind("<ButtonRelease-1>", self.release)
        root.bind("<Escape>", lambda _event: self.dismiss_menu() or self.back())
        root.protocol("WM_DELETE_WINDOW", root.destroy)
        self.home()
        self.check_connection()
        self.tick()
        root.after(75, self.poll)

    def check_connection(self):
        self.background("connection", lambda: mac_request("/health"))

    def text(self, x, y, value, size=14, color=INK, bold=False, anchor="w"):
        return self.canvas.create_text(x, y, text=value, fill=color,
                                       font=(FONT, size, "bold" if bold else "normal"), anchor=anchor)

    def round_rect(self, x, y, w, h, r, color, outline=""):
        xs, ys = x + w, y + h
        points = (x + r, y, xs - r, y, xs, y, xs, y + r, xs, ys - r, xs, ys,
                  xs - r, ys, x + r, ys, x, ys, x, ys - r, x, y + r, x, y)
        return self.canvas.create_polygon(points, smooth=True, splinesteps=24, fill=color,
                                          outline=outline, width=1 if outline else 0)

    def line(self, points, color, width=2):
        return self.canvas.create_line(*points, fill=color, width=width,
                                       capstyle="round", joinstyle="round")

    def clear(self):
        self.dismiss_menu()
        if self.draft is not None:
            self.draft.destroy()
            self.draft = None
        self.canvas.delete("all")
        self.hits = []
        self.key_faces = {}
        self.canvas.create_image(0, 0, image=self.backdrop, anchor="nw", tags=("backdrop",))

    def keycap(self, x, y, w, h, radius=14, depth=5, gold=False):
        key = (w, h, depth, radius, gold)
        if key not in self.cap_images:
            self.cap_images[key] = key_images(self.canvas, *key)
        base, face = self.cap_images[key]
        self.canvas.create_image(x-16, y-16, image=base, anchor="nw")
        return self.canvas.create_image(x, y, image=face, anchor="nw")

    def card(self, x, y, w, h, radius=20, color=CARD):
        key = (w, h, radius, color)
        if key not in self.cards:
            surface = Image.new("RGBA", (2*w, 2*h+8))
            draw = ImageDraw.Draw(surface)
            draw.rounded_rectangle((0, 8, 2*w-1, 2*h+7), radius*2, "#9db1b6")
            draw.rounded_rectangle((0, 0, 2*w-1, 2*h-1), radius*2, color, "white", 2)
            self.cards[key] = scaled_image(self.canvas, surface)
        return self.canvas.create_image(x, y, image=self.cards[key], anchor="nw")

    def register_key(self, x, y, w, h, face, action):
        tag = "face" + str(face)
        for item in self.canvas.find_all():
            if item >= face:
                self.canvas.addtag_withtag(tag, item)
        self.key_faces[x, y] = tag
        self.hits.append((x, y, x+w, y+h, action))

    def button(self, x, y, w, h, title, action, primary=False):
        face = self.keycap(x, y, w, h, gold=primary)
        label = self.text(x+w/2, y+(h-5)/2, title, 15, INK, True, "center")
        self.register_key(x, y, w, h, face, action)
        return label

    def header(self, title):
        for i, height in enumerate((11, 23, 34, 18, 10)):
            x = 25 + i*7
            self.round_rect(x, 37-height/2, 4, height, 2, INK)
        self.text(70, 37, title, 22, INK, True)
        self.timer_label = self.text(505, 37, "", 13, INK, True, "e")
        self.connection_halo = self.canvas.create_oval(532, 28, 550, 46, outline="")
        self.connection_dot = self.canvas.create_oval(536, 32, 546, 42, outline="")
        self.connection_label = self.text(558, 37, self.connected, 13, INK)
        self.refresh_connection()
        face = self.keycap(674, 12, 104, 50, radius=15, depth=4)
        self.canvas.create_image(698, 35, image=self.icons["exit"])
        self.text(739, 35, "退出", 15, INK, True, "center")
        self.register_key(674, 12, 104, 50, face, self.root.destroy)

    def home(self, notice=""):
        self.clear()
        self.state = "home"
        self.header("语音面板")
        self.canvas.create_text(215, 37, text=notice, width=300, fill=INK,
                                font=(FONT, -16), anchor="w")
        buttons = {
            "mic": ("按住说话", "record"),
            "camera": ("拍照传图", self.show_camera),
            "plus": ("新对话", self.open_new_chat),
            "timer": ("计时器", self.show_timer),
            "plan": ("每日清单", self.show_plan),
        }
        for name, x, y, w, h in HOME_KEYS:
            title, action = buttons[name]
            if name == "mic":
                face = self.keycap(x, y, w, h, radius=24, depth=8, gold=True)
                self.canvas.create_image(x+w/2, y+109, image=self.icons[name])
                self.text(x+w/2, y+196, title, 26, INK, True, "center")
                self.text(x+w/2, y+235, "松手核对文字", 13, "#70411c", anchor="center")
            else:
                face = self.keycap(x, y, w, h, radius=19, depth=6)
                self.canvas.create_image(x+w/2, y+44, image=self.icons[name])
                self.text(x+w/2, y+98, title, 19, INK, True, "center")
            self.register_key(x, y, w, h, face, action)
        if self.started is not None or self.elapsed:
            face = self.round_rect(22, 381, 332, 76, 20, "#fffaf0")
            self.timer_label = self.text(42, 411, "", 15, INK, True)
            self.home_digits = self.canvas.create_text(329, 410, anchor="e", fill=INK,
                                                        font=("DejaVu Sans Mono", -34, "bold"))
            self.round_rect(43, 438, 289, 6, 3, "#d8e2e1")
            self.home_progress = self.line((46,441,46,441), "#e47936", 6)
            self.register_key(22, 381, 332, 76, face, self.show_timer)
            self.update_timer()

    def refresh_connection(self):
        online = self.connected == "Mac 已连接"
        halo, dot = ("#abe0d0", "#087758") if online else ("#f4d5b0", "#a34b21")
        self.canvas.itemconfigure(self.connection_label, text=self.connected)
        self.canvas.itemconfigure(self.connection_dot, fill=dot)
        self.canvas.itemconfigure(self.connection_halo, fill=halo)

    def show_timer(self):
        self.clear()
        self.state = "timer"
        self.header("计时器")
        self.card(22, 78, 365, 326, 26)
        self.canvas.create_oval(62, 98, 348, 384, outline="#dce7e8", width=9)
        self.orbit = self.canvas.create_arc(62, 98, 348, 384, start=90, extent=0,
                                            outline=ORANGE, style="arc", width=9)
        for i in range(60):
            angle = math.pi*i/30
            dx, dy = math.cos(angle), math.sin(angle)
            length = 9 if i % 5 == 0 else 3
            self.line((205+132*dx, 241+132*dy, 205+(132-length)*dx, 241+(132-length)*dy),
                      MUTED if length == 9 else BORDER, 2)
        self.canvas.create_image(205, 157, image=self.icons["timer"])
        self.timer_status = self.text(205, 203, "", 14, MUTED, True, "center")
        self.digits = self.canvas.create_text(205, 248, fill=INK, font=("DejaVu Sans Mono", -44, "bold"))
        self.text(205, 305, "此刻，只做一件事", 13, MUTED, anchor="center")
        self.button(406, 76, 178, 56, "倒计时", lambda: self.configure_timer(True), self.countdown)
        self.button(596, 76, 178, 56, "正计时", lambda: self.configure_timer(False), not self.countdown)
        if self.countdown:
            self.text(407, 166, "专注时长", 13, MUTED, True)
            for x, minutes in ((406, 30), (596, 40)):
                self.button(x, 191, 178, 58, f"{minutes} 分钟",
                            lambda m=minutes: self.configure_timer(True, m), self.minutes == minutes)
        else:
            self.text(590, 201, "从零开始，记录专注时间", 16, INK, anchor="center")
        self.timer_tip = self.text(590, 279, "返回首页后仍会继续计时", 12, MUTED, anchor="center")
        label = "继续" if self.elapsed else "开始"
        if self.started is not None:
            label = "暂停"
        if self.finished:
            label = "再来一次"
        self.timer_button = self.button(406, 304, 368, 53, label, self.toggle_timer, True)
        self.button(406, 368, 178, 44, "返回", self.back)
        self.button(596, 368, 178, 44, "重置", self.reset_timer)
        self.update_timer()

    def configure_timer(self, countdown, minutes=None):
        if self.started is not None or (self.elapsed and not self.finished):
            self.canvas.itemconfigure(self.timer_tip, text="请先重置，再切换模式或时长")
            return
        self.countdown = countdown
        if minutes:
            self.minutes = minutes
        self.reset_timer()

    def reset_timer(self):
        self.started = None
        self.elapsed = 0
        self.finished = False
        self.show_timer()

    def toggle_timer(self):
        if self.started is None:
            if self.finished:
                self.elapsed = 0
                self.finished = False
            self.started = time.monotonic()
        else:
            self.elapsed += time.monotonic() - self.started
            self.started = None
        self.show_timer()

    def update_timer(self):
        elapsed = self.elapsed
        if self.started is not None:
            elapsed += time.monotonic() - self.started
        duration = self.minutes * 60
        if self.countdown and elapsed >= duration and not self.finished:
            self.elapsed, self.started, self.finished = duration, None, True
            self.root.bell()
            if self.state == "timer":
                self.canvas.itemconfigure(self.timer_button, text="再来一次")
                self.canvas.itemconfigure(self.timer_tip, text="休息一下吧")
        seconds = max(0, duration-int(elapsed)) if self.countdown else int(elapsed)
        digits = f"{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}"
        status = "倒计时" if self.countdown else "正计时"
        if self.finished:
            status = "专注完成"
        elif self.started is None and self.elapsed:
            status = "已暂停"
        if self.state == "timer":
            fraction = max(0, 1-elapsed/duration) if self.countdown else elapsed % 60 / 60
            self.canvas.itemconfigure(self.orbit, extent=-359.99*fraction)
            self.canvas.itemconfigure(self.timer_status, text=status)
            self.canvas.itemconfigure(self.digits, text=digits)
        elif self.state in ("home", "opening_chat"):
            self.canvas.itemconfigure(self.timer_label, text=status)
            self.canvas.itemconfigure(self.home_digits, text=digits)
            progress = min(1, elapsed/duration) if self.countdown else elapsed % 60 / 60
            self.canvas.coords(self.home_progress, 46, 441, 46+283*progress, 441)
        elif self.started is not None or self.elapsed:
            self.canvas.itemconfigure(self.timer_label, text=status if self.finished else f"{status}  {digits}")

    def tick(self):
        if self.started is not None or self.elapsed:
            self.update_timer()
        if self.state == "plan":
            if self.plan_day != date.today().isoformat():
                self.show_plan()
            elif self.plan_version != self.plan_db.execute("PRAGMA data_version").fetchone():
                self.show_plan(self.plan_page)
        self.root.after(250, self.tick)

    def show_plan(self, page=0):
        self.clear()
        self.state = "plan"
        self.header("每日清单")
        self.plan_day = date.today().isoformat()
        self.plan_version = self.plan_db.execute("PRAGMA data_version").fetchone()
        tasks = self.plan_db.execute("SELECT id, title, done FROM tasks WHERE day=? ORDER BY id",
                                     (self.plan_day,)).fetchall()
        total = len(tasks)
        done = sum(row[2] for row in tasks)
        pages = max(1, (total+3)//4)
        self.plan_page = min(page, pages-1)
        self.text(29, 80, self.plan_day, 14, MUTED, True)
        self.round_rect(194, 75, 424, 10, 5, CARD)
        if done:
            self.round_rect(194, 75, max(10, 424*done/total), 10, 5, TEAL)
        self.text(773, 80, f"完成 {done} / {total}", 14, TEAL, True, "e")
        if not tasks:
            self.card(22, 109, 756, 237)
            self.canvas.create_image(400, 173, image=self.icons["plan"])
            self.text(400, 233, "今天还没有计划", 21, INK, True, "center")
            self.text(400, 276, "在 Mac 上告诉 Codex「把这些事加入今天的清单」", 14, MUTED, anchor="center")
        start = self.plan_page*4
        for i, (task_id, title, checked) in enumerate(tasks[start:start+4]):
            y = 103+i*64
            face = self.card(26, y, 748, 56, 14, "#ddf4e9" if checked else CARD)
            self.round_rect(47, y+15, 26, 26, 7, TEAL if checked else "", TEAL if checked else MUTED)
            if checked:
                self.line((53, y+28, 58, y+33, 67, y+23), "white", 3)
            if len(title) > 31:
                title = title[:30] + "\n" + title[30:]
            self.canvas.create_text(92, y+28, text=title, fill=MUTED if checked else INK,
                                    font=(FONT, -21, "overstrike" if checked else "normal"),
                                    anchor="w", width=660)
            self.register_key(26, y, 748, 58, face, lambda t=task_id: self.toggle_task(t))
        self.button(26, 366, 114, 46, "返回", self.back)
        if self.plan_page:
            self.button(452, 366, 110, 46, "上一页", lambda: self.show_plan(self.plan_page-1))
        if pages > 1:
            self.round_rect(570, 371, 85, 34, 15, CARD)
            self.text(612, 387, f"{self.plan_page+1} / {pages}", 13, MUTED, anchor="center")
        if self.plan_page+1 < pages:
            self.button(664, 366, 110, 46, "下一页", lambda: self.show_plan(self.plan_page+1))

    def toggle_task(self, task_id):
        with self.plan_db:
            self.plan_db.execute("UPDATE tasks SET done=1-done WHERE id=? AND day=?",
                                 (task_id, date.today().isoformat()))
        self.show_plan(self.plan_page)

    def editor(self, title, text="", detail="", animated=False):
        self.clear()
        self.header(title)
        self.action_row = min(354, self.canvas.winfo_height() - 66)
        card_bottom = self.action_row - 36
        self.card(26, 78, 748, card_bottom-78)
        recording = self.state == "recording"
        self.round_rect(49, 100, 12, 12, 6, ORANGE if recording else TEAL)
        self.editor_label = self.text(74, 106, detail, 13, MUTED, True)
        self.clock = self.text(746, 106, "", 14, INK, True, "e")
        self.line((50, 131, 748, 131), "#dce7e8", 1)
        self.draft = tk.Text(self.canvas, bg=CARD, fg=INK, relief="flat",
                             borderwidth=0, highlightthickness=0, wrap="word", font=(FONT, 21),
                             insertbackground=INK, selectbackground=GOLD, selectforeground=INK,
                             padx=0, pady=6)
        self.draft.insert("1.0", text)
        self.draft.bind("<ButtonPress-1>", lambda _: "break" if self.dismiss_menu() else None)
        self.canvas.create_window(50, 138, anchor="nw", width=700,
                                  height=card_bottom-(189 if recording else 150), window=self.draft)
        if self.state == "review":
            self.feedback = self.text(26, self.action_row-16, "", 12, MUTED)
            self.editor_buttons()
        else:
            self.meter = [
                self.round_rect(51+i*12, card_bottom-25-height/2, 6, height, 3, BORDER)
                for i, height in enumerate((8, 14, 23, 15, 27, 32, 18, 24, 12, 28, 20, 10, 17, 12, 7))
            ]
            self.record_hint = self.text(747, card_bottom-25, "松开手指后完成转写", 13, MUTED, anchor="e")
        if animated:
            self.canvas.addtag_withtag("enter", "!backdrop")
            self.canvas.move("enter", 36, 0)
            for i, dx in enumerate((-12, -10, -7, -5, -2), 1):
                self.root.after(i*19, lambda shift=dx: self.canvas.move("enter", shift, 0))

    def editor_buttons(self):
        row = self.action_row
        self.button(26, row, 89, 54, "返回", self.back)
        self.button(125, row, 120, 54, "按住重录", self.begin)
        self.button(255, row, 128, 54, "按住续说", self.add_voice)
        self.destination_label = self.button(
            393, row, 174, 54,
            self.destination_title(),
            self.choose_destination,
        )
        self.send_label = self.button(577, row, 197, 54, "发送到 Mac",
                                      self.send, primary=True)
        self.canvas.itemconfigure(self.feedback, text=self.destination_hint())


    def press(self, event):
        if self.dismiss_menu():
            return
        for x, y, right, bottom, action in self.hits:
            if x <= event.x <= right and y <= event.y <= bottom:
                if self.state == "opening_chat" and action != self.root.destroy:
                    break
                tag = self.key_faces[x, y]
                self.canvas.move(tag, 0, 3)
                self.root.after(100, lambda face=tag: self.canvas.move(face, 0, -3))
                if action == "record":
                    self.begin()
                elif self.state == "home" and action != self.root.destroy:
                    self.root.after(70, lambda face=tag, run=action:
                                    run() if self.canvas.find_withtag(face) else None)
                else:
                    action()
                break

    def release(self, _event):
        if self.state == "recording":
            self.stop()

    def begin(self, append=False):
        if self.state not in ("home", "review"):
            return
        from_review = self.state == "review"
        previous = self.draft.get("1.0", "end-1c") if from_review else ""
        try:
            self.capture = Capture(self.results)
        except OSError:
            if from_review:
                self.canvas.itemconfigure(self.feedback, text="无法开启 USB 麦克风。草稿已保留。")
            else:
                self.home("无法开启 USB 麦克风。")
            return
        self.previous_draft = previous
        self.prefix = previous if append and previous.strip() else ""
        if self.prefix and not self.prefix.endswith("\n"):
            self.prefix += "\n"
        self.state = "recording"
        self.editor("语音输入", self.prefix, "正在启动麦克风…", animated=True)
        self.draft.configure(state="disabled")
        self.canvas.grab_set()

    def stop(self):
        self.canvas.grab_release()
        self.capture.stop()
        self.state = "finalizing"
        self.canvas.itemconfigure(self.editor_label, text="正在转写…")
        self.canvas.itemconfigure(self.record_hint, text="已停止录音")

    def back(self):
        self.stop_camera()
        self.photo = self.photo_preview = None
        if self.capture:
            self.capture.cancel()
            self.capture = None
        self.action = None
        self.home()

    def show_camera(self):
        self.clear()
        self.state = "photo"
        self.header("拍照传图")
        self.action_row = min(350, self.canvas.winfo_height()-66)
        bottom = self.action_row-12
        self.card(26, 78, 209, bottom-78)
        self.card(247, 78, 527, bottom-78, color="#f4f9fa")
        self.text(130, 112, "摄像头", 16, INK, True, "center")
        self.photo_feedback = self.text(130, 189, "", 13, MUTED, True, "center")
        self.photo_status("点击「开始拍照」\n打开实时取景")
        mid = (78+bottom)/2
        for x, dx in ((271, 1), (750, -1)):
            for y, dy in ((102, 1), (bottom-24, -1)):
                self.line((x+20*dx, y, x, y, x, y+20*dy), "#82a6b4", 3)
        self.camera_icon = self.canvas.create_image(510, mid-24, image=self.icons["camera"])
        self.photo_placeholder = self.text(510, mid+35, "摄像头未开启", 15, MUTED, False, "center")
        self.photo_area = (510, mid, 505, bottom-94)
        self.photo_image = self.canvas.create_image(*self.photo_area[:2])
        self.camera_button = self.button(47, bottom-72, 167, 51, "开始拍照",
                                         self.begin_photo, primary=True)
        self.button(26, self.action_row, 96, 54, "返回", self.back)
        self.destination_label = self.button(134, self.action_row, 220, 54,
                                             self.destination_title(), self.choose_destination)
        self.send_label = self.button(539, self.action_row, 235, 54, "传输图片", self.send_photo, primary=True)

    def begin_photo(self):
        if self.state != "photo" or self.photo_deadline is not None or self.action is not None:
            return
        if self.camera is None:
            self.start_camera()
        elif self.photo_frame_seen is not None:
            self.photo_deadline = time.monotonic()+3
            self.photo_seconds = 3
            self.show_countdown()

    def start_camera(self):
        if self.camera_closing and self.camera_closing.process.poll() is None:
            self.photo_status("摄像头正在切换，请再点一次。")
            return
        try:
            self.camera = CameraPreview()
        except OSError:
            self.photo_status("摄像头无法启动。")
            return
        self.photo = None
        self.photo_frame_seen = None
        self.canvas.itemconfigure(self.camera_icon, state="normal")
        self.canvas.itemconfigure(self.photo_placeholder, state="normal", text="等待实时画面")
        self.canvas.itemconfigure(self.photo_image, image="")
        self.photo_preview = None
        self.canvas.itemconfigure(self.camera_button, text="正在取景…")
        self.photo_status("正在打开摄像头…")

    def stop_camera(self):
        if self.camera is not None:
            self.camera.stop()
            self.camera_closing = self.camera
            self.camera = None
        self.photo_deadline = None
        self.photo_seconds = None
        self.photo_frame_seen = None

    def show_countdown(self):
        self.canvas.itemconfigure(self.photo_feedback, text=str(self.photo_seconds),
                                  font=(FONT, 38, "bold"), fill=ORANGE)
        self.canvas.itemconfigure(self.camera_button, text="拍摄中…")

    def update_camera(self):
        if self.camera is None:
            return
        latest = self.camera.latest
        now = time.monotonic()
        if self.camera.process.poll() is not None or now - (latest[0] if latest else self.camera.started) > 5:
            self.stop_camera()
            self.canvas.itemconfigure(self.camera_button, text="重新取景")
            self.photo_status("取景中断，请重新打开摄像头。")
            return
        if self.photo_deadline is not None:
            seconds = max(0, math.ceil(self.photo_deadline-now))
            if seconds != self.photo_seconds:
                self.photo_seconds = seconds
                if seconds:
                    self.show_countdown()
                else:
                    self.photo_status("正在定格…")
            if latest and latest[0] >= self.photo_deadline:
                self.stop_camera()
                try:
                    self.show_photo(latest[1])
                except OSError:
                    self.photo_status("照片无法预览，请重拍。")
                return
        if latest and latest[0] != self.photo_frame_seen:
            first = self.photo_frame_seen is None
            try:
                self.display_photo(latest[1])
            except OSError:
                return
            self.photo_frame_seen = latest[0]
            if first:
                self.canvas.itemconfigure(self.camera_button, text="拍照")
                self.photo_status("实时取景中\n点「拍照」后\n倒计时 3 秒")

    def photo_status(self, value):
        self.canvas.itemconfigure(self.photo_feedback, text=value, width=175, justify="center", fill=MUTED,
                                  font=(FONT, 13, "bold"))

    def display_photo(self, jpeg):
        with Image.open(BytesIO(jpeg)) as photo:
            photo.draft("RGB", self.photo_area[2:])
            photo.thumbnail(self.photo_area[2:], Image.Resampling.LANCZOS)
            pixels = BytesIO()
            photo.convert("RGB").save(pixels, "PPM")
            self.photo_preview = tk.PhotoImage(master=self.root, data=pixels.getvalue(), format="PPM")
        self.canvas.itemconfigure(self.photo_image, image=self.photo_preview)
        self.canvas.itemconfigure(self.camera_icon, state="hidden")
        self.canvas.itemconfigure(self.photo_placeholder, state="hidden")

    def show_photo(self, jpeg):
        self.canvas.itemconfigure(self.camera_button, text="重新取景")
        self.display_photo(jpeg)
        self.photo = jpeg
        self.photo_status("已拍照\n可重新取景或传输")

    def send_photo(self):
        if self.state != "photo" or self.camera is not None or self.action is not None:
            return
        if self.photo is None:
            self.photo_status("请先拍照。")
            return
        jpeg, target = self.photo, self.photo_target
        action = self.action = object()
        self.photo_status("正在传输…")
        self.background(action, lambda: mac_request("/image?target="+target, jpeg))

    def open_new_chat(self):
        self.home("正在打开 Codex 新对话…")
        self.state = "opening_chat"
        self.deliver("", "new")

    def add_voice(self):
        if self.state == "review":
            self.begin(append=True)

    def destination_title(self):
        if self.state == "photo":
            return self.targets.get(self.photo_target, "Mac 下载文件夹") + "  ▾"
        return "Codex 新对话  ▾" if self.target == "new" else (
            self.targets.get(self.target, self.target) + "  ▾"
        )

    def destination_hint(self):
        if self.target == "new":
            return "在 Codex 新对话中填好草稿。"
        return "草稿将粘贴到所选应用的当前光标。"

    def dismiss_menu(self):
        if self.destination_menu is None:
            return False
        self.destination_menu.destroy()
        self.destination_menu = None
        return True

    def choose_destination(self):
        if self.state not in ("review", "photo"):
            return
        self.dismiss_menu()
        menu = self.destination_menu = tk.Frame(self.canvas, bg=BORDER, padx=2, pady=2)
        if self.state == "photo":
            selected = self.photo_target
            options = [("downloads", "Mac 下载文件夹"), *self.targets.items()]
        else:
            selected = self.target
            options = [("codex", "Codex · 当前对话"), ("new", "Codex · 新对话")]
            options.extend((target, label) for target, label in self.targets.items() if target != "codex")
        height = min(52, (self.action_row-12)//len(options))
        for i, (target, label) in enumerate(options):
            button = tk.Button(menu, text=label, relief="flat", borderwidth=0,
                               bg=GOLD if target == selected else CARD,
                               fg=INK, highlightthickness=0,
                               activebackground="#ffe6a6", activeforeground=INK, font=(FONT, 15),
                               command=lambda chosen=target: self.set_destination(chosen))
            button.place(x=0, y=i*height, width=236, height=height-1)
        menu.place(x=134 if self.state == "photo" else 393, y=self.action_row-4,
                   anchor="sw", width=240, height=len(options)*height+4)
        menu.lift()

    def set_destination(self, target):
        self.dismiss_menu()
        if self.state == "photo":
            self.photo_target = target
            self.canvas.itemconfigure(self.destination_label, text=self.destination_title())
            return
        self.target = target
        self.canvas.itemconfigure(self.destination_label, text=self.destination_title())
        self.canvas.itemconfigure(self.feedback, text=self.destination_hint())

    def send(self):
        if self.state != "review":
            return
        text = self.draft.get("1.0", "end-1c").strip()
        if not text:
            self.canvas.itemconfigure(self.feedback, text="还没有可发送的文字。")
            return
        self.state = "sending"
        self.canvas.itemconfigure(self.send_label, text="正在发送…")
        self.draft.configure(state="disabled")
        self.deliver(text, self.target)

    def deliver(self, text, target):
        action = self.action = object()
        self.background(action, lambda: mac_request("/paste", {
            "text": text, "newChat": target == "new",
            "target": "codex" if target == "new" else target,
        }))

    def background(self, event, function):
        def run():
            try:
                self.results.put((event, None, function()))
            except Exception as exc:
                self.results.put((event, None, str(exc)))
        threading.Thread(target=run, daemon=True).start()

    def poll(self):
        while True:
            try:
                event, capture, value = self.results.get_nowait()
            except queue.Empty:
                break
            if event == "connection":
                connected = isinstance(value, dict) and value.get("ok") is True
                self.connected = "Mac 已连接" if connected else "Mac 未连接"
                if connected and "targets" in value:
                    self.targets = {app["id"]: app["label"] for app in value["targets"]}
                self.refresh_connection()
                self.root.after(4500, self.check_connection)
            elif self.state == "photo" and event is self.action:
                self.action = None
                if isinstance(value, dict):
                    status = value.get("result")
                    if status == "photo_saved":
                        self.photo_status("已存到 Mac 下载文件夹。")
                    elif status == "photo_sent":
                        self.photo_status("已粘贴，请在 Mac 确认附件。")
                    else:
                        self.photo_status(DRAFT_STATUS.get(status, "Mac 未确认接收。"))
                else:
                    self.photo_status(value)
            elif event is self.action and self.state in ("sending", "opening_chat"):
                self.action = None
                status = value.get("result") if isinstance(value, dict) else None
                feedback = DRAFT_STATUS.get(status, "Mac 返回了未知状态。") if status else value
                if self.state == "opening_chat":
                    self.home(feedback)
                else:
                    self.state = "review"
                    self.draft.configure(state="normal")
                    self.canvas.itemconfigure(self.send_label, text="发送到 Mac")
                    if status == "pasted":
                        self.home("已填入当前输入框，尚未提交。")
                    else:
                        self.canvas.itemconfigure(self.feedback, text=feedback)
            elif capture is not None and capture is self.capture:
                if event == "preview" and self.state == "recording":
                    self.draft.configure(state="normal")
                    self.draft.delete("1.0", "end")
                    self.draft.insert("1.0", self.prefix + value)
                    self.draft.see("end")
                    self.draft.configure(state="disabled")
                elif event in ("final", "error"):
                    self.canvas.grab_release()
                    self.capture = None
                    self.state = "review"
                    recognized = value.strip() if event == "final" else ""
                    text = self.prefix + recognized if recognized else self.previous_draft
                    self.editor("核对文字", text, "确认片段后发送到电脑")
                    if not recognized:
                        message = value if event == "error" else "没有识别到文字，请再试一次。"
                        self.canvas.itemconfigure(self.feedback, text=message)
        if self.state == "photo":
            self.update_camera()
        if self.state == "recording":
            seconds = min(30, int(time.monotonic() - self.capture.started))
            self.canvas.itemconfigure(self.clock, text=f"00:{seconds:02}")
            level = self.capture.level()
            if level is not None:
                self.canvas.itemconfigure(self.editor_label, text="正在听 · 请说话")
            else:
                level = 0
            for i, item in enumerate(self.meter):
                self.canvas.itemconfigure(item, fill=ORANGE if i < level*15 else BORDER)
        self.root.after(75, self.poll)

    def cleanup(self):
        self.plan_db.close()
        self.stop_camera()
        if self.capture:
            self.capture.cancel()


def main():
    if sys.argv[1:2] == ["--add-plan"]:
        try:
            day = date.fromisoformat(sys.argv[2]) if len(sys.argv) > 2 else date.today()
            count = add_plan(day.isoformat(), sys.stdin)
        except (ValueError, sqlite3.Error) as exc:
            sys.exit(str(exc))
        print(f"{day} 新增 {count} 项计划")
        return
    runtime = Path(os.environ.get("XDG_RUNTIME_DIR") or tempfile.gettempdir())
    with (runtime / "pi-voice-panel.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        app = tk.Tk()
        panel = Panel(app)
        try:
            app.mainloop()
        finally:
            panel.cleanup()


if __name__ == "__main__":
    main()
