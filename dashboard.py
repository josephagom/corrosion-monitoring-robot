#!/usr/bin/env python3
"""
Corrosion Robot Dashboard  (modern dark UI)

    pip install requests opencv-python numpy pillow
    (optional ML: pip install tensorflow  + put a Teachable Machine 'keras_model.h5' next to this file)

Three monitoring heads
    1. CLIMATE      - DHT22 on the robot vs live weather from wttr.in; humidity >= 80 % RH keeps metal wet
    2. VISION       - rust detection on the ESP32-CAM image (colour segmentation, or a Keras model if present)
    3. CONDUCTIVITY - probe reading vs a clean-metal baseline (press "Set baseline" on clean metal)

Controls: W A S D to drive (hold), SPACE = stop.
"""
import os
import math
import time
import queue
import threading
from datetime import datetime
from collections import deque
from urllib.parse import quote

import cv2
import numpy as np
import requests
import tkinter as tk
from PIL import Image, ImageTk

# ----------------------------- CONFIG -----------------------------
ESP_IP = "192.168.18.24"      # fixed in the ESP32-CAM firmware
CITY = "Port Harcourt"        # reference weather location for wttr.in
BASE = f"http://{ESP_IP}"

HUM_ALARM = 80.0              # % RH: above this a metal surface is considered wet
RUST_PCT_ALARM = 8.0          # % of pixels that look like rust
COND_DELTA_ALARM = 60         # ADC counts (0-1023) away from the clean baseline
DRIVE_SPEED = 70              # default motor speed in %

TEMP_MIN, TEMP_MAX = 0, 60    # temperature gauge range (deg C)
VIDEO_SIZE = (640, 480)       # size of the camera view at scale 1 (the UI rescales with the window)
HISTORY = 120                 # points kept in each trend chart (1 point per second)
UI_SCALE = None               # start size: None = fit the screen; or e.g. 0.8 (1.0 = original design size)

ML_MODEL = "keras_model.h5"   # optional: Teachable Machine / Keras image classifier (224x224 input)
ML_RUST_CLASS = 0             # index of the "rust" class in that model
ML_ALARM = 0.6                # rust probability that triggers the vision alarm
# -------------------------------------------------------------------

# ------------------------------ THEME ------------------------------
BG, CARD, CARD2, BORDER = "#0d1117", "#161b22", "#1f2733", "#2b3544"
TEXT, MUTED = "#e6edf3", "#8b98a9"
CYAN, BLUE, PURPLE = "#4cc9f0", "#58a6ff", "#a78bfa"
GOOD, WARN, ORANGE, BAD = "#3fb950", "#e3b341", "#f0883e", "#f85149"


VIDEO_BASE = VIDEO_SIZE
S = 1.0                       # UI scale factor in screen pixels, set by fit() to match the window size


def px(v):
    return max(1, int(round(v * S)))


def F(size, bold=False):      # size in points at scale 1; negative = pixels, so it follows S exactly
    size = -max(9, int(round(size * S * 4 / 3)))
    return ("Segoe UI", size, "bold") if bold else ("Segoe UI", size)


def blend(c1, c2, t):
    a = [int(c1[i:i + 2], 16) for i in (1, 3, 5)]
    b = [int(c2[i:i + 2], 16) for i in (1, 3, 5)]
    return "#%02x%02x%02x" % tuple(int(a[i] * (1 - t) + b[i] * t) for i in range(3))


state = {
    "frame": None, "rust_pct": 0.0, "ml": None, "fps": 0.0,
    "data": None, "weather": None, "baseline": None,
}

# ---------- optional ML model ----------
model = None
if os.path.exists(ML_MODEL):
    try:
        from keras.models import load_model
        model = load_model(ML_MODEL, compile=False)
        print("ML model loaded")
    except Exception as e:
        print("ML model not loaded, using colour detection only:", e)


def ml_rust_score(frame):
    img = cv2.cvtColor(cv2.resize(frame, (224, 224)), cv2.COLOR_BGR2RGB).astype(np.float32)
    img = img / 127.5 - 1.0
    return float(model.predict(img[None], verbose=0)[0][ML_RUST_CLASS])


# ---------- colour-based rust detection ----------
RUST_LOW = np.array([5, 90, 50])       # HSV (OpenCV: H 0-179): orange-brown hues
RUST_HIGH = np.array([25, 255, 230])
KERNEL = np.ones((5, 5), np.uint8)


def detect_rust(frame):
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, RUST_LOW, RUST_HIGH)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, KERNEL)      # remove speckle
    pct = 100.0 * cv2.countNonZero(mask) / mask.size
    out = frame.copy()
    sel = mask > 0
    out[sel] = (out[sel] * 0.5 + np.array([0, 0, 127])).astype(np.uint8)   # tint rust red
    return out, pct


# ---------- background workers ----------
def camera_loop():
    last = time.time()
    while True:
        try:
            r = requests.get(f"{BASE}/capture", timeout=3)
            frame = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                raise ValueError("bad frame")
            out, pct = detect_rust(frame)
            state["ml"] = ml_rust_score(frame) if model else None
            state["rust_pct"] = pct
            now = time.time()
            inst = 1.0 / max(now - last, 1e-3)
            last = now
            state["fps"] = 0.8 * state["fps"] + 0.2 * inst
            state["frame"] = out
        except Exception:
            state["frame"] = None
            state["fps"] = 0.0
            time.sleep(0.5)


def data_loop():
    while True:
        try:
            state["data"] = requests.get(f"{BASE}/data", timeout=2).json()
        except Exception:
            state["data"] = None
        time.sleep(0.5)


def weather_loop():
    while True:
        wait = 30
        try:
            cur = requests.get(f"https://wttr.in/{quote(CITY)}", params={"format": "j1"},
                               timeout=15).json()["current_condition"][0]
            state["weather"] = {
                "temp": float(cur["temp_C"]),
                "hum": float(cur["humidity"]),
                "feels": float(cur["FeelsLikeC"]),
                "wind": float(cur["windspeedKmph"]),
                "desc": cur["weatherDesc"][0]["value"],
                "time": datetime.now().strftime("%H:%M"),
            }
            wait = 600
        except Exception:
            pass
        time.sleep(wait)


cmd_q = queue.Queue()


def cmd_worker():                     # one worker keeps commands in order
    while True:
        params = cmd_q.get()
        try:
            requests.get(f"{BASE}/cmd", params=params, timeout=2)
        except Exception:
            pass


def send(**params):
    cmd_q.put(params)


for fn in (camera_loop, data_loop, weather_loop, cmd_worker):
    threading.Thread(target=fn, daemon=True).start()


# ============================ WIDGETS ============================
class Btn(tk.Label):
    """Flat label-based button (looks the same on Windows, macOS and Linux)."""

    def __init__(self, parent, text, command=None, on_press=None, on_release=None,
                 bg=CARD2, hover=BORDER, fg=TEXT, size=10, **kw):
        super().__init__(parent, text=text, bg=bg, fg=fg, font=F(size, True),
                         padx=px(12), pady=px(7), cursor="hand2", **kw)
        self.base, self.hover = bg, hover
        self.command, self.on_press, self.on_release = command, on_press, on_release
        self.bind("<Enter>", lambda e: self.config(bg=self.hover))
        self.bind("<Leave>", lambda e: self.config(bg=self.base))
        self.bind("<ButtonPress-1>", self._down)
        self.bind("<ButtonRelease-1>", self._up)

    def _down(self, _):
        self.config(bg=CYAN, fg=BG)
        if self.on_press:
            self.on_press()

    def _up(self, _):
        self.config(bg=self.hover, fg=TEXT)
        if self.on_release:
            self.on_release()
        if self.command:
            self.command()


class Gauge(tk.Canvas):
    """270-degree arc gauge with big value, unit, sub line and an optional marker tick."""

    def __init__(self, parent, title, unit):
        super().__init__(parent, width=px(180), height=px(175), bg=CARD, highlightthickness=0)
        self.title, self.unit = title, unit
        self._key = None
        self.set(None, "--", "", MUTED)

    def set(self, frac, text, sub="", color=CYAN, marker=None):
        key = (None if frac is None else round(frac, 3), text, sub, color, marker)
        if key == self._key:
            return
        self._key = key
        self.delete("all")
        cx, cy, r = px(90), px(95), px(64)
        box = (cx - r, cy - r, cx + r, cy + r)
        self.create_text(cx, px(12), text=self.title, fill=MUTED, font=F(9, True))
        self.create_arc(*box, start=225, extent=-270, style="arc", width=px(12), outline=BORDER)
        if frac is not None and frac > 0.005:
            self.create_arc(*box, start=225, extent=-270 * min(frac, 1), style="arc",
                            width=px(12), outline=color)
        if marker is not None:
            a = math.radians(225 - 270 * min(max(marker, 0), 1))
            self.create_line(cx + (r - px(11)) * math.cos(a), cy - (r - px(11)) * math.sin(a),
                             cx + (r + px(10)) * math.cos(a), cy - (r + px(10)) * math.sin(a),
                             fill=TEXT, width=px(2))
        self.create_text(cx, cy - px(6), text=text, fill=TEXT, font=F(24, True))
        self.create_text(cx, cy + px(18), text=self.unit, fill=MUTED, font=F(9))
        self.create_text(cx, cy + px(48), text=sub, fill=MUTED, font=F(9))


SPARK_DATA, SPARK_LATEST = {}, {}       # chart history by title, kept when the UI is rebuilt


class Spark(tk.Canvas):
    """Small live trend chart with filled area, latest value and an optional reference line."""

    def __init__(self, parent, title, color, ymin=None, ymax=None, min_span=1.0,
                 ref_color=MUTED, ref_label=""):
        super().__init__(parent, width=px(200), height=px(100), bg=CARD2, highlightthickness=0)
        self.title, self.color = title, color
        self.ymin, self.ymax, self.min_span = ymin, ymax, min_span
        self.ref, self.ref_color, self.ref_label = None, ref_color, ref_label
        self.data = SPARK_DATA.setdefault(title, deque(maxlen=HISTORY))
        self.latest = SPARK_LATEST.get(title, "")
        self.bind("<Configure>", lambda e: self.draw())

    def push(self, value, text):
        self.data.append(value)
        self.latest = SPARK_LATEST[self.title] = text
        self.draw()

    def draw(self):
        self.delete("all")
        w, h = self.winfo_width(), self.winfo_height()
        if w < 40:
            return
        self.create_text(px(10), px(12), text=self.title, anchor="w", fill=MUTED, font=F(8, True))
        self.create_text(w - px(10), px(12), text=self.latest, anchor="e", fill=self.color, font=F(10, True))
        if len(self.data) < 2:
            self.create_text(w / 2, h / 2 + px(8), text="collecting data...", fill=MUTED, font=F(9))
            return

        vals = list(self.data)
        allv = vals + ([self.ref] if self.ref is not None else [])
        lo = self.ymin if self.ymin is not None else min(allv)
        hi = self.ymax if self.ymax is not None else max(allv)
        if hi - lo < self.min_span:
            if self.ymin is not None:
                hi = lo + self.min_span
            else:
                mid = (hi + lo) / 2
                lo, hi = mid - self.min_span / 2, mid + self.min_span / 2
        elif self.ymin is None and self.ymax is None:
            pad = (hi - lo) * 0.1
            lo, hi = lo - pad, hi + pad

        left, right, top, bottom = px(10), w - px(10), px(26), h - px(8)
        step = (right - left) / (HISTORY - 1)

        def Y(v):
            return bottom - (min(max(v, lo), hi) - lo) / (hi - lo) * (bottom - top)

        if self.ref is not None:
            y = Y(self.ref)
            self.create_line(left, y, right, y, dash=(px(4), px(3)), fill=self.ref_color)
            if self.ref_label:
                self.create_text(left + px(2), y - px(7), text=self.ref_label, anchor="w",
                                 fill=self.ref_color, font=F(7))

        pts = []
        n = len(vals)
        for i, v in enumerate(vals):
            pts += [right - (n - 1 - i) * step, Y(v)]
        self.create_polygon(pts + [pts[-2], bottom, pts[0], bottom],
                            fill=blend(self.color, CARD2, 0.82), outline="")
        self.create_line(*pts, fill=self.color, width=px(2), smooth=True)
        d = px(3)
        self.create_oval(pts[-2] - d, pts[-1] - d, pts[-2] + d, pts[-1] + d,
                         fill=self.color, outline=CARD2)


class HeadRow(tk.Frame):
    """One corrosion head: status dot, name, detail and OK / ALARM / N/A pill."""

    def __init__(self, parent, name):
        super().__init__(parent, bg=CARD)
        self.dot = tk.Canvas(self, width=px(14), height=px(14), bg=CARD, highlightthickness=0)
        self.dot.pack(side="left", padx=(0, px(8)))
        self.oval = self.dot.create_oval(px(2), px(2), px(12), px(12), fill=MUTED, outline="")
        tk.Label(self, text=name, bg=CARD, fg=TEXT, font=F(10, True), width=14,
                 anchor="w").pack(side="left")
        self.detail = tk.Label(self, text="", bg=CARD, fg=MUTED, font=F(9), anchor="w")
        self.detail.pack(side="left", fill="x", expand=True)
        self.pill = tk.Label(self, text="N/A", bg=MUTED, fg=BG, font=F(8, True), width=7, pady=px(2))
        self.pill.pack(side="right")

    def update_state(self, alarm, detail):
        txt, col = ("N/A", MUTED) if alarm is None else (("ALARM", BAD) if alarm else ("OK", GOOD))
        self.dot.itemconfig(self.oval, fill=col)
        self.pill.config(text=txt, bg=col)
        self.detail.config(text=detail)


def card(parent, title=None):
    f = tk.Frame(parent, bg=CARD, highlightbackground=BORDER, highlightthickness=1)
    if title:
        tk.Label(f, text=title.upper(), bg=CARD, fg=MUTED, font=F(8, True)).pack(
            anchor="w", padx=px(14), pady=(px(10), px(4)))
    return f


# ============================== UI ==============================
try:                                          # Windows: draw at the real screen resolution (sharp, not stretched)
    import ctypes
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
except Exception:
    try:
        ctypes.windll.user32.SetProcessDPIAware()
    except Exception:
        pass

root = tk.Tk()
root.title("Corrosion Robot Dashboard")
root.configure(bg=BG)
DPI = root.winfo_fpixels("1i") / 96           # 1.0 at 100 % Windows scaling, 1.5 at 150 %, ...
root.minsize(round(560 * DPI), round(360 * DPI))

# ---- driving (independent of the widgets, so it survives a re-layout)
KEYS = {"w": (1, 1), "s": (-1, -1), "a": (-1, 1), "d": (1, -1)}   # (left, right)
held, pending, last = set(), {}, [0, 0]
speed_var = tk.IntVar(value=DRIVE_SPEED)


def drive():
    l = r = 0
    for k in held:
        l += KEYS[k][0]
        r += KEYS[k][1]
    sp = speed_var.get()
    l = max(-1, min(1, l)) * sp
    r = max(-1, min(1, r)) * sp
    if [l, r] != last:
        last[:] = [l, r]
        send(l=l, r=r)


def press(k):
    if k in pending:
        root.after_cancel(pending.pop(k))
    held.add(k)
    drive()


def release(k):
    pending.pop(k, None)
    held.discard(k)
    drive()


def stop_all():
    held.clear()
    drive()
    last[:] = [0, 0]
    send(l=0, r=0)


def placeholder(text):
    img = np.full((VIDEO_SIZE[1], VIDEO_SIZE[0], 3), (23, 17, 13), np.uint8)
    fs, th_ = 0.8 * S, max(1, round(2 * S))
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, fs, th_)
    cv2.putText(img, text, ((VIDEO_SIZE[0] - tw) // 2, (VIDEO_SIZE[1] + th) // 2),
                cv2.FONT_HERSHEY_SIMPLEX, fs, (169, 152, 139), th_, cv2.LINE_AA)
    return ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))


app = None


def build_ui():
    """(Re)build every widget at the current scale S. Live data lives in `state` and SPARK_*, so nothing is lost."""
    global app, VIDEO_SIZE, NO_CAM, video, conn, fps_lbl, clock, banner, v_main, v_sub
    global g_temp, g_hum, g_cond, wx_temp, wx_desc, wx_stats, wx_diff
    global sp_temp, sp_hum, sp_cond, sp_rust, head_rows
    if app is not None:
        app.destroy()
    app = tk.Frame(root, bg=BG)
    app.pack(fill="both", expand=True)
    VIDEO_SIZE = (px(VIDEO_BASE[0]), px(VIDEO_BASE[1]))
    shown_frame[0] = None

    # ---- header
    header = tk.Frame(app, bg=BG)
    header.pack(fill="x", padx=px(16), pady=(px(12), px(4)))
    tk.Label(header, text="CORROSION ROBOT", bg=BG, fg=TEXT, font=F(16, True)).pack(side="left")
    tk.Label(header, text="  inspection dashboard", bg=BG, fg=MUTED, font=F(10)).pack(
        side="left", pady=(px(5), 0))
    clock = tk.Label(header, text="", bg=BG, fg=MUTED, font=F(10))
    clock.pack(side="right", padx=(px(12), 0))
    fps_lbl = tk.Label(header, text="", bg=CARD2, fg=MUTED, font=F(9, True), padx=px(10), pady=px(4))
    fps_lbl.pack(side="right", padx=px(6))
    conn = tk.Label(header, text="● CONNECTING", bg=CARD2, fg=MUTED, font=F(9, True),
                    padx=px(10), pady=px(4))
    conn.pack(side="right", padx=px(6))

    body = tk.Frame(app, bg=BG)
    body.pack(fill="both", expand=True, padx=px(16), pady=(px(4), px(14)))
    left = tk.Frame(body, bg=BG)
    left.pack(side="left", anchor="n")
    right = tk.Frame(body, bg=BG)
    right.pack(side="left", fill="both", expand=True, padx=(px(14), 0))

    # ---- camera card
    NO_CAM = placeholder("Waiting for camera...")
    cam = card(left, "Live camera")
    cam.pack(fill="x")
    video = tk.Label(cam, image=NO_CAM, bg="black", bd=0)
    video.pack(padx=px(14), pady=(0, px(14)))
    video.image = NO_CAM

    lower = tk.Frame(left, bg=BG)
    lower.pack(fill="x", pady=(px(14), 0))

    # ---- controls card
    ctrl = card(lower, "Controls")
    ctrl.pack(side="left", fill="both", expand=True)
    ctrl_in = tk.Frame(ctrl, bg=CARD)
    ctrl_in.pack(padx=px(14), pady=(0, px(14)), fill="x")

    pad = tk.Frame(ctrl_in, bg=CARD)
    pad.pack(side="left")
    for text, key, r_, c_ in (("▲", "w", 0, 1), ("◀", "a", 1, 0), ("▶", "d", 1, 2), ("▼", "s", 2, 1)):
        Btn(pad, text, width=3, size=12,
            on_press=lambda k=key: press(k), on_release=lambda k=key: release(k)
            ).grid(row=r_, column=c_, padx=px(2), pady=px(2))
    Btn(pad, "■", command=stop_all, bg=blend(BAD, CARD, 0.6), hover=BAD, width=3, size=12
        ).grid(row=1, column=1, padx=px(2), pady=px(2))

    side = tk.Frame(ctrl_in, bg=CARD)
    side.pack(side="left", fill="x", expand=True, padx=(px(18), 0))
    tk.Label(side, text="SPEED", bg=CARD, fg=MUTED, font=F(8, True)).pack(anchor="w")
    speed_val = tk.Label(side, text=f"{speed_var.get()} %", bg=CARD, fg=TEXT, font=F(14, True))
    speed_val.pack(anchor="w")
    tk.Scale(side, from_=10, to=100, orient="horizontal", variable=speed_var, showvalue=False,
             bg=CARD, fg=TEXT, troughcolor=CARD2, activebackground=CYAN, highlightthickness=0,
             bd=0, sliderrelief="flat", length=px(170), width=px(15), sliderlength=px(30),
             command=lambda v: speed_val.config(text=f"{int(float(v))} %")).pack(anchor="w", pady=(px(2), px(8)))
    tk.Label(side, text="W A S D hold  ·  SPACE stop", bg=CARD, fg=MUTED, font=F(8)).pack(anchor="w")

    # ---- weather card
    wx = card(lower, f"Live weather · {CITY}")
    wx.pack(side="left", fill="both", expand=True, padx=(px(14), 0))
    wx_in = tk.Frame(wx, bg=CARD)
    wx_in.pack(padx=px(14), pady=(0, px(14)), fill="both", expand=True)
    wx_temp = tk.Label(wx_in, text="--°", bg=CARD, fg=TEXT, font=F(34, True))
    wx_temp.pack(anchor="w")
    wx_desc = tk.Label(wx_in, text="waiting for wttr.in...", bg=CARD, fg=CYAN, font=F(10, True))
    wx_desc.pack(anchor="w")
    wx_stats = tk.Label(wx_in, text="", bg=CARD, fg=MUTED, font=F(9), justify="left")
    wx_stats.pack(anchor="w", pady=(px(8), 0))
    wx_diff = tk.Label(wx_in, text="", bg=CARD, fg=TEXT, font=F(9, True), justify="left")
    wx_diff.pack(anchor="w", pady=(px(4), 0))

    # ---- verdict banner
    banner = tk.Frame(right, bg=GOOD)
    banner.pack(fill="x")
    v_main = tk.Label(banner, text="", bg=GOOD, fg="white", font=F(16, True), anchor="w")
    v_main.pack(fill="x", padx=px(16), pady=(px(10), 0))
    v_sub = tk.Label(banner, text="", bg=GOOD, fg="white", font=F(9), anchor="w")
    v_sub.pack(fill="x", padx=px(16), pady=(0, px(10)))

    # ---- gauges
    gcard = card(right, "Live readings")
    gcard.pack(fill="x", pady=(px(14), 0))
    grow = tk.Frame(gcard, bg=CARD)
    grow.pack(padx=px(8), pady=(0, px(8)), fill="x")
    g_temp = Gauge(grow, "TEMPERATURE", "°C")
    g_hum = Gauge(grow, "HUMIDITY", "% RH")
    g_cond = Gauge(grow, "CONDUCTIVITY", "/ 1023")
    for g in (g_temp, g_hum, g_cond):
        g.pack(side="left", expand=True)

    brow = tk.Frame(gcard, bg=CARD)
    brow.pack(padx=px(14), pady=(0, px(12)), fill="x")
    tk.Label(brow, text="Probe baseline:", bg=CARD, fg=MUTED, font=F(9)).pack(side="left")
    Btn(brow, "Set on clean metal", size=9,
        command=lambda: state.update(baseline=state["data"]["cond"]) if state["data"] else None
        ).pack(side="left", padx=px(8))
    Btn(brow, "Clear", size=9, command=lambda: state.update(baseline=None)).pack(side="left")

    # ---- trends
    tcard = card(right, "Trends · last 2 min")
    tcard.pack(fill="x", pady=(px(14), 0))
    tgrid = tk.Frame(tcard, bg=CARD)
    tgrid.pack(padx=px(14), pady=(0, px(14)), fill="x")
    tgrid.columnconfigure((0, 1), weight=1, uniform="t")
    sp_temp = Spark(tgrid, "TEMPERATURE °C", CYAN, min_span=4, ref_color=MUTED, ref_label="outside")
    sp_hum = Spark(tgrid, "HUMIDITY % RH", BLUE, ymin=0, ymax=100, ref_color=BAD, ref_label="alarm")
    sp_cond = Spark(tgrid, "CONDUCTIVITY", PURPLE, min_span=40, ref_color=MUTED, ref_label="baseline")
    sp_rust = Spark(tgrid, "RUST COVERAGE %", ORANGE, ymin=0, min_span=10, ref_color=BAD, ref_label="alarm")
    sp_temp.ref = state["weather"]["temp"] if state["weather"] else None
    sp_hum.ref = HUM_ALARM
    sp_cond.ref = state["baseline"]
    sp_rust.ref = RUST_PCT_ALARM
    for i, s in enumerate((sp_temp, sp_hum, sp_cond, sp_rust)):
        s.grid(row=i // 2, column=i % 2, sticky="ew", padx=px(4), pady=px(4))

    # ---- corrosion heads
    hcard = card(right, "Corrosion heads")
    hcard.pack(fill="x", pady=(px(14), 0))
    hin = tk.Frame(hcard, bg=CARD)
    hin.pack(padx=px(14), pady=(0, px(12)), fill="x")
    head_rows = [HeadRow(hin, n) for n in ("1  Climate", "2  Vision", "3  Conductivity")]
    for hr in head_rows:
        hr.pack(fill="x", pady=px(4))

# ---- keyboard
root.bind("<KeyPress>", lambda e: (press(e.keysym.lower()) if e.keysym.lower() in KEYS
                                   else stop_all() if e.keysym.lower() == "space" else None))


def on_key_release(e):                    # small delay hides keyboard auto-repeat flicker
    k = e.keysym.lower()
    if k in KEYS:
        pending[k] = root.after(60, release, k)


root.bind("<KeyRelease>", on_key_release)


def heartbeat():                          # re-send while moving so the robot's fail-safe stays happy
    if last != [0, 0]:
        send(l=last[0], r=last[1])
    root.after(250, heartbeat)


# ---------- evaluation + refresh ----------
VERDICTS = ["ALL CLEAR", "WATCH", "WARNING", "CORROSION LIKELY"]
VCOLORS = [GOOD, "#b8921a", ORANGE, BAD]
shown_frame = [None]


def draw_badge(img, text, bgr):
    fs, th_ = 0.55 * S, max(1, round(S))
    (tw, th), _ = cv2.getTextSize(text, cv2.FONT_HERSHEY_SIMPLEX, fs, th_)
    m = px(12)
    cv2.rectangle(img, (m, m), (m + tw + px(20), m + th + px(16)), bgr, -1)
    cv2.putText(img, text, (m + px(10), m + th + px(8)), cv2.FONT_HERSHEY_SIMPLEX, fs,
                (255, 255, 255), th_, cv2.LINE_AA)


def refresh():
    d, w, f = state["data"], state["weather"], state["frame"]
    base = state["baseline"]
    dht_ok = bool(d and d["dht_ok"])

    # ---- heads
    h1 = (d["hum"] >= HUM_ALARM and d["temp"] > 0) if dht_ok else None
    ml = state["ml"]
    if f is None:
        h2 = None
    else:
        h2 = (ml >= ML_ALARM) if ml is not None else (state["rust_pct"] >= RUST_PCT_ALARM)
    h3 = (abs(d["cond"] - base) >= COND_DELTA_ALARM) if (d and base is not None) else None

    head_rows[0].update_state(h1, f"RH ≥ {HUM_ALARM:.0f} %")
    head_rows[1].update_state(h2, "rust in image" + (f"  ·  ML {ml * 100:.0f} %" if ml is not None else ""))
    head_rows[2].update_state(h3, f"Δ ≥ {COND_DELTA_ALARM}" if base is not None else "set a baseline first")

    score = sum(1 for h in (h1, h2, h3) if h)
    na = sum(1 for h in (h1, h2, h3) if h is None)
    col = VCOLORS[score]
    for wdg in (banner, v_main, v_sub):
        wdg.config(bg=col)
    v_main.config(text=VERDICTS[score])
    v_sub.config(text=f"{score} of 3 heads alarming" + (f"   ·   {na} not reporting" if na else ""))

    # ---- camera
    if f is not None:
        if f is not shown_frame[0]:
            shown_frame[0] = f
            img = cv2.resize(f, VIDEO_SIZE)
            badge = f"RUST {state['rust_pct']:.1f} %" + (f"   ML {ml * 100:.0f} %" if ml is not None else "")
            draw_badge(img, badge, (73, 81, 248) if h2 else (80, 185, 63))
            tkimg = ImageTk.PhotoImage(Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB)))
            video.configure(image=tkimg)
            video.image = tkimg
    elif shown_frame[0] is not None:
        shown_frame[0] = None
        video.configure(image=NO_CAM)
        video.image = NO_CAM

    # ---- header
    if d is None:
        conn.config(text="● OFFLINE", fg=BAD)
    elif not d["nano_ok"]:
        conn.config(text="● NANO NOT ANSWERING (I2C)", fg=ORANGE)
    else:
        conn.config(text="● ONLINE", fg=GOOD)
    fps_lbl.config(text=f"{state['fps']:.0f} FPS" if f is not None else "NO VIDEO")
    clock.config(text=datetime.now().strftime("%H:%M:%S"))

    # ---- gauges
    if dht_ok:
        t, h = d["temp"], d["hum"]
        g_temp.set((t - TEMP_MIN) / (TEMP_MAX - TEMP_MIN), f"{t:.1f}",
                   f"{t - w['temp']:+.1f}° vs outside" if w else "", ORANGE if t > 40 else CYAN)
        hcol = BAD if h >= HUM_ALARM else (WARN if h >= HUM_ALARM - 10 else BLUE)
        g_hum.set(h / 100, f"{h:.0f}",
                  f"{h - w['hum']:+.0f} vs outside" if w else f"alarm ≥ {HUM_ALARM:.0f}",
                  hcol, marker=HUM_ALARM / 100)
    else:
        g_temp.set(None, "--", "no DHT22 reading", MUTED)
        g_hum.set(None, "--", "no DHT22 reading", MUTED, marker=HUM_ALARM / 100)
    if d:
        c = d["cond"]
        ccol = BAD if (base is not None and abs(c - base) >= COND_DELTA_ALARM) else PURPLE
        g_cond.set(c / 1023, str(c), f"Δ {c - base:+d}" if base is not None else "no baseline", ccol,
                   marker=(base / 1023) if base is not None else None)
    else:
        g_cond.set(None, "--", "", MUTED)

    # ---- weather card
    if w:
        wx_temp.config(text=f"{w['temp']:.0f}°C")
        wx_desc.config(text=w["desc"])
        wx_stats.config(text=f"Humidity   {w['hum']:.0f} % RH\nFeels like  {w['feels']:.0f} °C\n"
                             f"Wind          {w['wind']:.0f} km/h\nUpdated    {w['time']}")
        if dht_ok:
            wx_diff.config(text=f"Robot vs outside:  {d['temp'] - w['temp']:+.1f} °C   {d['hum'] - w['hum']:+.0f} % RH")
        else:
            wx_diff.config(text="")

    root.after(100, refresh)


def sample():                             # one point per second for the trend charts
    d, w = state["data"], state["weather"]
    if d and d["dht_ok"]:
        sp_temp.ref = w["temp"] if w else None
        sp_temp.push(d["temp"], f"{d['temp']:.1f} °C")
        sp_hum.push(d["hum"], f"{d['hum']:.0f} %")
    if d:
        sp_cond.ref = state["baseline"]
        sp_cond.push(d["cond"], str(d["cond"]))
    if state["frame"] is not None:
        sp_rust.push(state["rust_pct"], f"{state['rust_pct']:.1f} %")
    root.after(1000, sample)


def on_close():
    try:
        requests.get(f"{BASE}/cmd", params={"l": 0, "r": 0}, timeout=1)
    except Exception:
        pass
    root.destroy()


root.protocol("WM_DELETE_WINDOW", on_close)


# ---------- scaling: fit the layout to the screen at start, then to the window on every resize ----------
def work_area():
    w, h = root.winfo_screenwidth(), root.winfo_screenheight() - round(48 * DPI)
    try:
        wa = (ctypes.c_long * 4)()
        if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, wa, 0):     # SPI_GETWORKAREA
            w, h = wa[2] - wa[0], wa[3] - wa[1]
    except Exception:
        pass
    return w, h - round(40 * DPI)               # minus the window title bar


def fit(avail_w, avail_h, max_s):
    """Rebuild at the largest scale whose layout fits (avail_w x avail_h)."""
    global S
    for _ in range(3):                           # layout is nearly linear in S, so 1-2 passes settle it
        root.update_idletasks()
        need = min(avail_w / app.winfo_reqwidth(), avail_h / app.winfo_reqheight())
        new = max(0.45 * DPI, min(max_s, S * need * 0.99))
        if abs(new - S) / S < 0.02 and need >= 1:
            return
        S = new
        build_ui()


fit_job = [None]


def on_resize(e):
    if e.widget is not root or root.state() == "iconic" or e.width < 200:
        return
    if fit_job[0]:
        root.after_cancel(fit_job[0])
    fit_job[0] = root.after(200, lambda: fit(root.winfo_width(), root.winfo_height(), 3 * DPI))


S = DPI * (UI_SCALE or 1.0)
build_ui()
_aw, _ah = work_area()
if UI_SCALE is None:
    fit(_aw, _ah, DPI)                           # start no bigger than the original design
root.update_idletasks()
_w, _h = min(app.winfo_reqwidth(), _aw), min(app.winfo_reqheight(), _ah)
root.geometry(f"{_w}x{_h}+{max(0, (_aw - _w) // 2)}+{max(0, (_ah - _h) // 2)}")
root.bind("<Configure>", on_resize)
heartbeat()
refresh()
sample()
root.mainloop()
