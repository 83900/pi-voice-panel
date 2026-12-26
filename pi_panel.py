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
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from urllib import error, request
import wave
import zlib

from PIL import Image


INSTALL = Path(__file__).resolve().parent
WHISPER = Path.home() / "whisper.cpp"
MAC = "http://127.0.0.1:47631"
FONT = "Droid Sans Fallback"
BG, CARD, BORDER = "#191a24", "#151720", "#45495b"
WHITE, MUTED, PLUM, LIME = "#f6f4ff", "#c3c4d4", "#cbbbff", "#bdebc3"
VOICE_CAP = ("#ede7ff", "#a593ef", "#625397")
SHORTCUT_CAPS = (
    ("#ffe9f6", "#e3aad0", "#8f5e83"),
    ("#e3f6fe", "#9cc7ec", "#587799"),
    ("#ffedda", "#ebb58a", "#935f43"),
    ("#e3fbea", "#a3d6b4", "#577c69"),
)
UTILITY_CAP = ("#414452", "#2b2d3b", "#14151e")
SEND_CAP = ("#ebffcb", "#b6e47a", "#6b8b45")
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
    with wave.open(str(filename.with_suffix(".wav")), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(pcm[:len(pcm) // 2 * 2])
    # 16 kHz mono PCM holds 640 bytes per Whisper audio-context frame.
    frames = (len(pcm) + 639) // 640
    context = min(1500, max(256 if preview else 384, ((frames + 120 + 127) // 128) * 128))
    command = [
        str(WHISPER / "build/bin/whisper-cli"), "-m", str(WHISPER / "models/ggml-base.bin"),
        "-f", str(filename.with_suffix(".wav")), "-l", "zh", "-t", "4", "-nt", "-np",
        "-ac", str(context),
        "-otxt", "-of", str(filename), "--prompt", "请用简体中文记录这段话。",
    ]
    if preview:
        command.extend(["-bs", "1", "-bo", "1"])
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
                "-f", "S16_LE", "-c", "1", "-r", "16000", "-d", "30", str(self.raw),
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
            return min(1, volume(samples) / 3500)
        except OSError:
            return 0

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


def backdrop(canvas):
    """Draw a matte, softly lit enclosure without shipping image files."""
    width, height = 800, 480
    x_light = [math.exp(-((x-250)/310)**2) for x in range(width)]
    pixels = bytearray(f"P6\n{width} {height}\n255\n", "ascii")
    for y in range(height):
        top_light = math.exp(-((y-36)/250)**2)
        for x, h in enumerate(x_light):
            light = h * top_light
            grain = 2 if (x*13 + y*29 + x*y) % 11 == 0 else 0
            pixels.extend((23+int(21*light)+grain, 24+int(17*light)+grain,
                           34+int(26*light)+grain))
    return tk.PhotoImage(master=canvas, data=bytes(pixels), format="PPM")


def cap_image(canvas, width, height, radius, top, bottom):
    """Give each rounded key face a highlight and a translucent curved edge."""
    light, dark = (bytes.fromhex(color[1:]) for color in (top, bottom))
    pixels = bytearray()
    for y in range(height):
        mix = y / (height-1)
        shine = max(0, 4-y)*2
        face = bytes(min(255, int(a*(1-mix)+b*mix)+shine) for a, b in zip(light, dark))
        corner_y = max(radius-y, y-(height-1-radius), 0)
        edge = radius - math.sqrt(max(0, radius**2 - corner_y**2)) if corner_y else 0
        pixels.append(0)  # PNG row filter
        for x in range(width):
            coverage = min(x+1, width-x) - edge
            pixels.extend(face)
            pixels.append(int(255*max(0, min(1, coverage))))

    def chunk(name, data):
        return struct.pack("!I", len(data)) + name + data + struct.pack("!I", zlib.crc32(name+data))

    header = struct.pack("!2I5B", width, height, 8, 6, 0, 0, 0)
    png = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header)
    png += chunk(b"IDAT", zlib.compress(pixels, 3)) + chunk(b"IEND", b"")
    return tk.PhotoImage(master=canvas, data=png, format="PNG")


class Panel:
    def __init__(self, root):
        self.root = root
        self.canvas = tk.Canvas(root, width=800, height=480, bg=BG, highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        self.hits = []
        self.key_faces = {}
        self.cap_images = {}
        self.backdrop = backdrop(self.canvas)
        self.results = queue.Queue()
        self.capture = None
        self.action = None
        self.state = "home"
        self.connected = "正在连接"
        self.notice = ""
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

    def text(self, x, y, value, size=14, color=WHITE, bold=False, anchor="w"):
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

    def icon(self, name, x, y, color):
        if name == "mic":
            self.round_rect(x+7, y, 10, 20, 5, color)
            self.canvas.create_arc(x+2, y+4, x+22, y+27, start=180, extent=180,
                                   style="arc", outline=color, width=2)
            self.line((x+12, y+27, x+12, y+31, x+6, y+31, x+18, y+31), color)
        elif name == "plus":
            self.line((x+3, y+12, x+23, y+12), color)
            self.line((x+13, y+2, x+13, y+22), color)
        elif name == "camera":
            self.round_rect(x+1, y+5, 24, 17, 4, "", color)
            self.round_rect(x+8, y+2, 10, 4, 2, color)
            self.canvas.create_oval(x+9, y+9, x+17, y+17, outline=color, width=2)
        elif name == "timer":
            self.canvas.create_oval(x+3, y+5, x+23, y+25, outline=color, width=2)
            self.line((x+10, y+1, x+16, y+1), color)
            self.line((x+13, y+10, x+13, y+15, x+17, y+17), color)
        elif name == "plan":
            for dy in (5, 17):
                self.line((x+1, y+dy, x+4, y+dy+3, x+9, y+dy-3), color)
                self.line((x+13, y+dy, x+24, y+dy), color)

    def clear(self):
        self.dismiss_menu()
        if self.draft is not None:
            self.draft.destroy()
            self.draft = None
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self.backdrop, anchor="nw", tags=("backdrop",))
        border = self.round_rect(8, 7, 784, 466, 25, "", "#515365")
        self.canvas.addtag_withtag("backdrop", border)
        border = self.round_rect(10, 9, 780, 462, 23, "", "#242632")
        self.canvas.addtag_withtag("backdrop", border)
        self.hits = []
        self.key_faces = {}

    def keycap(self, x, y, w, h, radius, depth, palette):
        top, bottom, side = palette
        self.round_rect(x-2, y+depth-1, w+4, h+3, radius+1, "#0c0d14")
        self.round_rect(x, y+depth, w, h-depth, radius, side)
        key = (w, h-depth, radius, top, bottom)
        if key not in self.cap_images:
            self.cap_images[key] = cap_image(self.canvas, *key)
        return self.canvas.create_image(x, y, image=self.cap_images[key], anchor="nw")

    def register_key(self, x, y, w, h, face, action):
        tag = "face" + str(face)
        for item in self.canvas.find_all():
            if item >= face:
                self.canvas.addtag_withtag(tag, item)
        self.key_faces[x, y] = tag
        self.hits.append((x, y, x+w, y+h, action))

    def button(self, x, y, w, h, title, action, primary=False):
        face = self.keycap(x, y, w, h, 12, 5, SEND_CAP if primary else UTILITY_CAP)
        label = self.text(x+w/2, y+(h-5)/2, title, 15, BG if primary else WHITE,
                          True, "center")
        self.register_key(x, y, w, h, face, action)
        return label

    def header(self, title):
        self.text(28, 35, title, 25, WHITE, True)
        self.timer_label = self.text(570, 34, "", 13, PLUM, True, "e")
        color = LIME if self.connected == "Mac 已连接" else PLUM
        self.round_rect(588, 18, 113, 32, 15, "#191b26", "#494c5e")
        self.connection_halo = self.canvas.create_oval(
            600, 29, 610, 39, fill="#334b44" if color == LIME else "#554873", outline="")
        self.connection_dot = self.canvas.create_oval(602, 31, 608, 37, fill=color, outline="")
        self.connection_label = self.text(617, 34, self.connected, 11, MUTED)
        self.button(712, 17, 62, 37, "退出", self.root.destroy)

    def home(self, notice=""):
        self.clear()
        self.state = "home"
        self.notice = notice
        self.header("语音面板")
        self.round_rect(18, 60, 764, 327, 22, "#12131d", "#11121a")
        self.line((42, 62, 759, 62), "#0c0e17")
        self.line((43, 387, 758, 387), "#424553")
        x, y, w, h = 29, 72, 250, 304
        face = self.keycap(x, y, w, h, 22, 11, VOICE_CAP)
        self.round_rect(x+20, y+19, 58, 56, 15, "#c7b9f6", "#f4edff")
        self.icon("mic", x+37, y+31, "#292449")
        for i, height in enumerate((15, 26, 43, 26, 56, 78, 60, 39, 25, 44, 25, 14)):
            bx = x+28 + i*17
            self.round_rect(bx, y+142-height/2, 7, height, 3, "#7563b8")
        self.text(x+24, y+211, "按住说话", 26, "#251f42", True)
        self.text(x+24, y+248, "松手后检查文字", 14, "#322851")
        self.register_key(x, y, w, h, face, "record")
        shortcuts = (
            ("新对话", "打开空白 Codex 对话", "plus", self.open_new_chat),
            ("拍照传图", "拍照后选择接收位置", "camera", self.show_camera),
            ("月下计时", "正计时  ·  30 / 40 分钟", "timer", self.show_timer),
            ("每日清单", "查看计划，勾选完成", "plan", self.show_plan),
        )
        for i, (title, detail, icon, action) in enumerate(shortcuts):
            cx, cy = 293 + (i % 2)*245, 72 + (i // 2)*158
            palette = SHORTCUT_CAPS[i]
            face = self.keycap(cx, cy, 233, 146, 18, 9, palette)
            self.round_rect(cx+17, cy+16, 45, 43, 13, palette[1], palette[0])
            self.icon(icon, cx+27, cy+25, "#29243b")
            self.text(cx+18, cy+83, title, 20, "#201e32", True)
            self.text(cx+18, cy+113, detail, 12, "#28263b")
            self.register_key(cx, cy, 233, 146, face, action)
        self.text(29, 404, notice or "本地中文转写  ·  选择要接收草稿的 Mac 应用", 12, MUTED)

    def show_timer(self):
        self.clear()
        self.state = "timer"
        self.header("月下计时")
        self.round_rect(26, 70, 360, 337, 24, "#171525", "#4d4463")
        for x, y, r in ((64, 116, 2), (97, 99, 1), (310, 368, 2), (346, 341, 1),
                        (61, 349, 1), (350, 122, 2), (72, 167, 1), (330, 101, 1)):
            self.canvas.create_oval(x-r, y-r, x+r, y+r, fill="#efd6dc", outline="")
        self.canvas.create_oval(64, 96, 348, 380, outline="#423957", width=6)
        self.orbit = self.canvas.create_arc(64, 96, 348, 380, start=90, extent=0,
                                            outline="#f4bdcf", style="arc", width=6)
        self.canvas.create_oval(190, 132, 222, 164, fill="#ffe7c8", outline="")
        self.canvas.create_oval(200, 126, 228, 156, fill="#171525", outline="")
        self.timer_status = self.text(206, 190, "", 14, PLUM, True, "center")
        self.digits = self.canvas.create_text(206, 241, fill=WHITE, font=("DejaVu Sans Mono", -46, "bold"))
        self.text(206, 293, "此刻，只做一件事", 13, "#e8c1d6", anchor="center")
        self.button(406, 76, 178, 56, "倒计时", lambda: self.configure_timer(True), self.countdown)
        self.button(596, 76, 178, 56, "正计时", lambda: self.configure_timer(False), not self.countdown)
        if self.countdown:
            self.text(407, 166, "专注时长", 13, MUTED, True)
            for x, minutes in ((406, 30), (596, 40)):
                self.button(x, 191, 178, 58, f"{minutes} 分钟",
                            lambda m=minutes: self.configure_timer(True, m), self.minutes == minutes)
        else:
            self.text(590, 201, "从零开始，记录专注时间", 16, PLUM, anchor="center")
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
        self.round_rect(194, 75, 424, 10, 5, BORDER)
        if done:
            self.round_rect(194, 75, max(10, 424*done/total), 10, 5, LIME)
        self.text(773, 80, f"完成 {done} / {total}", 14, LIME, True, "e")
        if not tasks:
            self.text(400, 202, "今天还没有计划", 21, WHITE, True, "center")
            self.text(400, 249, "在 Mac 上告诉 Codex「把这些事加入今天的清单」", 14, MUTED, anchor="center")
        start = self.plan_page*4
        for i, (task_id, title, checked) in enumerate(tasks[start:start+4]):
            y = 103+i*64
            face = self.round_rect(26, y, 748, 58, 13, "#20312f" if checked else CARD, BORDER)
            self.round_rect(47, y+16, 26, 26, 7, LIME if checked else "", LIME if checked else MUTED)
            if checked:
                self.line((53, y+29, 58, y+34, 67, y+24), BG, 3)
            if len(title) > 31:
                title = title[:30] + "\n" + title[30:]
            self.canvas.create_text(92, y+29, text=title, fill=MUTED if checked else WHITE,
                                    font=(FONT, -21, "overstrike" if checked else "normal"),
                                    anchor="w", width=660)
            self.register_key(26, y, 748, 58, face, lambda t=task_id: self.toggle_task(t))
        self.button(26, 366, 114, 46, "返回", self.back)
        if self.plan_page:
            self.button(452, 366, 110, 46, "上一页", lambda: self.show_plan(self.plan_page-1))
        if pages > 1:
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
        self.round_rect(26, 79, 748, card_bottom - 73, 20, "#2a2c3a")
        self.round_rect(26, 75, 748, card_bottom - 75, 20, CARD, "#10111a")
        self.line((48, 77, 751, 77), "#10111a")
        self.line((48, card_bottom, 751, card_bottom), BORDER)
        self.editor_label = self.text(50, 111, detail, 13, PLUM, True)
        self.clock = self.text(742, 111, "", 12, MUTED, anchor="e")
        self.draft = tk.Text(self.canvas, bg=CARD, fg=WHITE, relief="flat",
                             borderwidth=0, highlightthickness=0, wrap="word", font=(FONT, 21),
                             insertbackground=WHITE, selectbackground="#4e4277", padx=0, pady=6)
        self.draft.insert("1.0", text)
        self.draft.bind("<ButtonPress-1>", lambda _: "break" if self.dismiss_menu() else None)
        self.canvas.create_window(50, 138, anchor="nw", width=700,
                                  height=card_bottom-166, window=self.draft)
        self.meter = [
            self.round_rect(52+i*12, card_bottom-17, 5, 4, 2, "#666375") for i in range(15)
        ]
        self.feedback = self.text(26, self.action_row-18, "", 12, MUTED)
        if self.state == "review":
            self.editor_buttons()
        else:
            self.text(26, self.action_row+22, "松开手指后完成转写", 15, MUTED)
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
        self.editor("正在听", self.prefix, "正在听，文字会逐段出现", animated=True)
        self.draft.configure(state="disabled")
        self.canvas.grab_set()

    def stop(self):
        self.canvas.grab_release()
        self.capture.stop()
        self.state = "finalizing"
        self.canvas.itemconfigure(self.editor_label, text="正在生成最终稿…")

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
        self.round_rect(26, 75, 209, bottom-75, 20, CARD, BORDER)
        self.round_rect(247, 75, 527, bottom-75, 20, "#10121b", BORDER)
        self.text(47, 106, "摄像头", 15, PLUM, True)
        self.photo_feedback = self.text(130, 182, "点击下方打开实时取景", 13, WHITE, True, "center")
        self.photo_placeholder = self.text(510, (75+bottom)/2, "摄像头未开启", 18, MUTED, False, "center")
        self.photo_area = (510, (75+bottom)/2, 505, bottom-91)
        self.photo_image = self.canvas.create_image(*self.photo_area[:2])
        self.camera_button = self.button(47, bottom-72, 167, 51, "开始拍照",
                                         self.begin_photo, primary=True)
        self.button(26, self.action_row, 96, 54, "返回", self.back)
        self.destination_label = self.button(134, self.action_row, 220, 54,
                                             self.destination_title(), self.choose_destination)
        self.send_label = self.button(539, self.action_row, 235, 54, "传输图片", self.send_photo)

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
                                  font=(FONT, 38, "bold"))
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
                self.photo_status("实时取景。点「拍照」后倒计时 3 秒。")

    def photo_status(self, value):
        self.canvas.itemconfigure(self.photo_feedback, text=value, width=175,
                                  font=(FONT, 13, "bold"))

    def display_photo(self, jpeg):
        with Image.open(BytesIO(jpeg)) as photo:
            photo.draft("RGB", self.photo_area[2:])
            photo.thumbnail(self.photo_area[2:], Image.Resampling.LANCZOS)
            pixels = BytesIO()
            photo.convert("RGB").save(pixels, "PPM")
            self.photo_preview = tk.PhotoImage(master=self.root, data=pixels.getvalue(), format="PPM")
        self.canvas.itemconfigure(self.photo_image, image=self.photo_preview)
        self.canvas.itemconfigure(self.photo_placeholder, state="hidden")

    def show_photo(self, jpeg):
        self.canvas.itemconfigure(self.camera_button, text="重新取景")
        self.display_photo(jpeg)
        self.photo = jpeg
        self.photo_status("已拍照。可以重新取景或传输。")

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
                               bg=PLUM if target == selected else CARD,
                               fg=BG if target == selected else WHITE, highlightthickness=0,
                               activebackground=LIME, activeforeground=BG, font=(FONT, 15),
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
                self.canvas.itemconfigure(self.connection_label, text=self.connected)
                self.canvas.itemconfigure(self.connection_dot, fill=LIME if connected else PLUM)
                self.canvas.itemconfigure(self.connection_halo, fill="#334b44" if connected else "#554873")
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
                        self.home("已填入所选应用的当前输入框，草稿待提交。")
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
            for i, item in enumerate(self.meter):
                self.canvas.itemconfigure(item, fill=LIME if i < level*15 else "#666375")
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
