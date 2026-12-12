"""What HA Desktop shows on screen while the voice assistant listens / thinks / speaks.

Looks (drawn with numpy + Pillow into native per-pixel-alpha "layered" windows, which are
click-through and always on top, so they work over any app and when the dashboard is hidden):

- jarvis : Jarvis HUD rings in the middle of the screen (or the user's own picture); reacts to the voice
- bar    : Alexa-style glowing light bar along the bottom or top edge
- glass  : coloured glass glow around the edge of the screen
- none   : nothing (just the mic button in the dashboard)

Everything runs on one background thread with its own message loop. Use Look.configure(),
Look.set_state() and Look.stop() from any thread.
"""
import colorsys
import ctypes as C
import ctypes.wintypes as W
import logging
import math
import os
import queue
import threading
import time

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

log = logging.getLogger("ha.look")

LOOK_DEFAULTS = {
    "look_style": "jarvis",     # jarvis | bar | glass | none
    "look_where": "screen",     # screen (on top of everything) | app (over the dashboard window only)
    "look_color": "#2fd0ff",
    "look_multi": True,         # blend in neighbouring colours
    "look_size": "medium",      # small | medium | large
    "look_bar_pos": "bottom",   # bottom | top
    "look_text": True,          # show what was heard and the reply
    "look_dim": True,           # darken the screen a little behind the Jarvis HUD
    "look_image": "",           # optional picture used instead of the Jarvis rings
}
LOOK_STYLES = {"jarvis": "Jarvis HUD", "bar": "Light bar", "glass": "Glass edge", "none": "Nothing"}
SIZES = {"small": 0.6, "medium": 1.0, "large": 1.45}
ERROR_COLOR = "#ff453a"
FPS = 24

# ------------------------------------------------------------------ Win32 (own DLL objects, so we
# never change argtypes that pywebview relies on)
u32 = C.WinDLL("user32", use_last_error=True)
g32 = C.WinDLL("gdi32")
k32 = C.WinDLL("kernel32")
LRESULT = C.c_ssize_t
WNDPROC = C.WINFUNCTYPE(LRESULT, W.HWND, W.UINT, W.WPARAM, W.LPARAM)


class WNDCLASSEXW(C.Structure):
    _fields_ = [("cbSize", W.UINT), ("style", W.UINT), ("lpfnWndProc", WNDPROC), ("cbClsExtra", C.c_int),
                ("cbWndExtra", C.c_int), ("hInstance", W.HINSTANCE), ("hIcon", W.HICON), ("hCursor", W.HANDLE),
                ("hbrBackground", W.HBRUSH), ("lpszMenuName", W.LPCWSTR), ("lpszClassName", W.LPCWSTR),
                ("hIconSm", W.HICON)]


class BITMAPINFOHEADER(C.Structure):
    _fields_ = [("biSize", W.DWORD), ("biWidth", C.c_long), ("biHeight", C.c_long), ("biPlanes", W.WORD),
                ("biBitCount", W.WORD), ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                ("biXPelsPerMeter", C.c_long), ("biYPelsPerMeter", C.c_long), ("biClrUsed", W.DWORD),
                ("biClrImportant", W.DWORD)]


class BLENDFUNCTION(C.Structure):
    _fields_ = [("BlendOp", C.c_ubyte), ("BlendFlags", C.c_ubyte), ("SourceConstantAlpha", C.c_ubyte),
                ("AlphaFormat", C.c_ubyte)]


class MONITORINFO(C.Structure):
    _fields_ = [("cbSize", W.DWORD), ("rcMonitor", W.RECT), ("rcWork", W.RECT), ("dwFlags", W.DWORD)]


u32.DefWindowProcW.argtypes = [W.HWND, W.UINT, W.WPARAM, W.LPARAM]
u32.DefWindowProcW.restype = LRESULT
u32.RegisterClassExW.argtypes = [C.POINTER(WNDCLASSEXW)]
u32.RegisterClassExW.restype = W.ATOM
u32.CreateWindowExW.argtypes = [W.DWORD, W.LPCWSTR, W.LPCWSTR, W.DWORD, C.c_int, C.c_int, C.c_int, C.c_int,
                                W.HWND, W.HMENU, W.HINSTANCE, W.LPVOID]
u32.CreateWindowExW.restype = W.HWND
u32.UpdateLayeredWindow.argtypes = [W.HWND, W.HDC, C.POINTER(W.POINT), C.POINTER(W.SIZE), W.HDC,
                                    C.POINTER(W.POINT), W.COLORREF, C.POINTER(BLENDFUNCTION), W.DWORD]
u32.ShowWindow.argtypes = [W.HWND, C.c_int]
u32.SetWindowPos.argtypes = [W.HWND, W.HWND, C.c_int, C.c_int, C.c_int, C.c_int, W.UINT]
u32.DestroyWindow.argtypes = [W.HWND]
u32.PeekMessageW.argtypes = [C.POINTER(W.MSG), W.HWND, W.UINT, W.UINT, W.UINT]
u32.TranslateMessage.argtypes = [C.POINTER(W.MSG)]
u32.DispatchMessageW.argtypes = [C.POINTER(W.MSG)]
u32.GetForegroundWindow.restype = W.HWND
u32.MonitorFromWindow.argtypes = [W.HWND, W.DWORD]
u32.MonitorFromWindow.restype = W.HMONITOR
u32.GetMonitorInfoW.argtypes = [W.HMONITOR, C.POINTER(MONITORINFO)]
u32.IsWindowVisible.argtypes = [W.HWND]
u32.IsIconic.argtypes = [W.HWND]
g32.CreateCompatibleDC.argtypes = [W.HDC]
g32.CreateCompatibleDC.restype = W.HDC
g32.CreateDIBSection.argtypes = [W.HDC, C.c_void_p, W.UINT, C.POINTER(C.c_void_p), W.HANDLE, W.DWORD]
g32.CreateDIBSection.restype = W.HBITMAP
g32.SelectObject.argtypes = [W.HDC, W.HGDIOBJ]
g32.SelectObject.restype = W.HGDIOBJ
g32.DeleteObject.argtypes = [W.HGDIOBJ]
g32.DeleteDC.argtypes = [W.HDC]
k32.GetModuleHandleW.restype = W.HMODULE

WS_POPUP = 0x80000000
WS_EX = 0x80000 | 0x20 | 0x80 | 0x8 | 0x8000000  # layered, transparent (click-through), toolwindow, topmost, noactivate
HWND_TOPMOST = W.HWND(-1)
CLASS_NAME = "HADesktopLook"


def _dpi_scale(hmon):
    try:
        x, y = W.UINT(), W.UINT()
        C.windll.shcore.GetDpiForMonitor(hmon, 0, C.byref(x), C.byref(y))
        return max(1.0, x.value / 96)
    except Exception:
        return 1.0


def monitor_rect(hwnd=None):
    """(x, y, w, h, scale) of the monitor showing hwnd (default: the window the user is using)."""
    mon = u32.MonitorFromWindow(hwnd or u32.GetForegroundWindow(), 2)  # nearest
    mi = MONITORINFO()
    mi.cbSize = C.sizeof(mi)
    if mon and u32.GetMonitorInfoW(mon, C.byref(mi)):
        r = mi.rcMonitor
        return r.left, r.top, r.right - r.left, r.bottom - r.top, _dpi_scale(mon)
    return 0, 0, u32.GetSystemMetrics(0), u32.GetSystemMetrics(1), 1.0


def window_rect(hwnd):
    """Visible bounds of a top-level window, or None if hidden/minimised."""
    if not hwnd or not u32.IsWindowVisible(hwnd) or u32.IsIconic(hwnd):
        return None
    r = W.RECT()
    if C.windll.dwmapi.DwmGetWindowAttribute(W.HWND(hwnd), 9, C.byref(r), C.sizeof(r)) != 0:
        u32.GetWindowRect(W.HWND(hwnd), C.byref(r))
    mon = u32.MonitorFromWindow(hwnd, 2)
    return r.left, r.top, r.right - r.left, r.bottom - r.top, _dpi_scale(mon)


# ------------------------------------------------------------------ pixels
def premul(rgb, a):
    """float rgb [h,w,3] 0..1 + alpha [h,w] 0..1 -> premultiplied BGRA uint8 for UpdateLayeredWindow."""
    a = np.clip(a, 0, 1)
    out = np.empty(a.shape + (4,), np.uint8)
    pm = rgb * (a[..., None] * 255) + 0.5
    out[..., 0] = pm[..., 2]
    out[..., 1] = pm[..., 1]
    out[..., 2] = pm[..., 0]
    out[..., 3] = a * 255 + 0.5
    np.minimum(out[..., :3], out[..., 3:4], out=out[..., :3])  # premultiplied colour can't exceed alpha
    return out


def pil_bgra(img):
    arr = np.asarray(img, dtype=np.float32) / 255
    return premul(arr[..., :3], arr[..., 3])


def hex_rgb(h):
    h = h if isinstance(h, str) and len(h) == 7 and h[0] == "#" else "#2fd0ff"
    try:
        return tuple(int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))
    except ValueError:
        return (0.18, 0.82, 1.0)


def shade(rgb, dh=0.0, dl=0.0):
    h, l, s = colorsys.rgb_to_hls(*rgb)
    return colorsys.hls_to_rgb((h + dh / 360) % 1, min(0.9, max(0.1, l + dl / 100)), s)


def palette(hexcol, multi):
    """c, c2, c3 like the settings preview: neighbouring hues when multi, else darker/lighter."""
    c = hex_rgb(hexcol)
    if multi:
        return c, shade(c, 45, -6), shade(c, -60, 4)
    return c, shade(c, 0, -14), shade(c, 0, 12)


def lut360(c, c2, c3):
    """Conic gradient c -> c2 -> c3 -> c2 -> c as 360 rgb rows."""
    stops = np.array([c, c2, c3, c2, c], np.float32)
    x = np.linspace(0, 4, 360, endpoint=False)
    i = np.floor(x).astype(int)
    f = (x - i)[:, None].astype(np.float32)
    return (stops[i] * (1 - f) + stops[np.minimum(i + 1, 4)] * f).astype(np.float32)


def font(size, bold=False):
    for name in (("seguisb.ttf", "segoeuib.ttf") if bold else ("segoeui.ttf",)) + ("arial.ttf",):
        try:
            return ImageFont.truetype(name, max(8, int(size)))
        except OSError:
            continue
    return ImageFont.load_default()


# ------------------------------------------------------------------ one layered window
class Layer:
    def __init__(self, hinst):
        self.hwnd = u32.CreateWindowExW(WS_EX, CLASS_NAME, "HA Desktop look", WS_POPUP, 0, 0, 1, 1,
                                        None, None, hinst, None)
        self.hdc = g32.CreateCompatibleDC(None)
        self.bmp = None
        self.bits = C.c_void_p()
        self.w = self.h = 0
        self.x = self.y = 0
        self.shown = False
        self.alpha = -1

    def put(self, bgra, x, y, alpha=255):
        h, w = bgra.shape[:2]
        if (w, h) != (self.w, self.h):
            if self.bmp:
                g32.DeleteObject(self.bmp)
            bi = BITMAPINFOHEADER(C.sizeof(BITMAPINFOHEADER), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
            self.bmp = g32.CreateDIBSection(self.hdc, C.byref(bi), 0, C.byref(self.bits), None, 0)
            g32.SelectObject(self.hdc, self.bmp)
            self.w, self.h = w, h
        C.memmove(self.bits, np.ascontiguousarray(bgra).ctypes.data, w * h * 4)
        self.x, self.y = int(x), int(y)
        self.blit(alpha, force=True)
        if not self.shown:
            u32.SetWindowPos(self.hwnd, HWND_TOPMOST, 0, 0, 0, 0, 0x1 | 0x2 | 0x10 | 0x40)  # nosize nomove noactivate show
            self.shown = True

    def blit(self, alpha, force=False):
        alpha = max(0, min(255, int(alpha)))
        if not self.w or (alpha == self.alpha and not force):
            return  # nothing changed: skip the (costly for big windows) update
        self.alpha = alpha
        bf = BLENDFUNCTION(0, 0, max(0, min(255, int(alpha))), 1)
        u32.UpdateLayeredWindow(self.hwnd, None, C.byref(W.POINT(self.x, self.y)), C.byref(W.SIZE(self.w, self.h)),
                                self.hdc, C.byref(W.POINT(0, 0)), 0, C.byref(bf), 2)

    def hide(self):
        if self.shown:
            u32.ShowWindow(self.hwnd, 0)
            self.shown = False

    def destroy(self):
        self.hide()
        u32.DestroyWindow(self.hwnd)
        if self.bmp:
            g32.DeleteObject(self.bmp)
        g32.DeleteDC(self.hdc)


# ------------------------------------------------------------------ the looks
class Scene:
    """Base: geometry + colours for one style, built when the look appears."""
    def __init__(self, cfg, rect, colour):
        self.cfg = cfg
        self.x, self.y, self.W, self.H, self.s = rect
        self.k = SIZES.get(cfg.get("look_size"), 1.0)
        self.c, self.c2, self.c3 = palette(colour, cfg.get("look_multi", True))
        self.lut = lut360(self.c, self.c2, self.c3)

    def text_anchor(self, bw, bh):
        """Where the text bubble goes (top-left) for a bubble of bw x bh."""
        m = int(40 * self.s)
        return self.x + (self.W - bw) // 2, self.y + self.H - bh - m - int(10 * self.s)

    def frame(self, layers, t, state, lv, alpha):
        raise NotImplementedError


class BarScene(Scene):
    def __init__(self, cfg, rect, colour):
        super().__init__(cfg, rect, colour)
        self.th = th = max(3, round(8 * self.k * self.s))
        self.hb = hb = th * 7
        self.top = cfg.get("look_bar_pos") == "top"
        d = np.arange(hb, dtype=np.float32)[::-1] if not self.top else np.arange(hb, dtype=np.float32)
        core = (d < th).astype(np.float32)
        g = np.maximum(d - th, 0)
        glow = 0.85 * np.exp(-(g / (th * 1.3)) ** 2) + 0.45 * np.exp(-(g / (th * 3.2)) ** 2)
        self.vprof = np.maximum(core, np.minimum(glow, 1))
        self.vcore = core
        self.vglow = np.where(core > 0, 0, glow)
        u = (np.arange(self.W, dtype=np.float32) + 0.5) / self.W
        self.u = u
        self.env = np.clip(np.minimum(u, 1 - u) / 0.18, 0, 1)
        mix = np.clip(1 - np.abs(u - 0.5) / 0.32, 0, 1)[:, None]
        self.col = np.array(self.c2, np.float32)[None] * (1 - mix) + np.array(self.c, np.float32)[None] * mix
        self.by = self.y if self.top else self.y + self.H - hb

    def text_anchor(self, bw, bh):
        m = self.th + int(40 * self.s)
        if self.top:
            return self.x + (self.W - bw) // 2, self.y + m
        return self.x + (self.W - bw) // 2, self.y + self.H - bh - m

    def frame(self, layers, t, state, lv, alpha):
        breath = 1.0
        if state == "thinking":
            cx = 0.18 + 0.64 * (0.5 - 0.5 * math.cos(math.pi * t / 1.1))
            wid = 0.17 * 0.9
        else:
            cx = 0.5
            if state == "speaking":
                breath = 0.75 + 0.25 * (0.5 + 0.5 * math.sin(2 * math.pi * t))
                lv = 0.25 + 0.25 * (0.5 + 0.5 * math.sin(2 * math.pi * t))
            wid = 0.17 * (0.4 + lv * 2.2) / 1.2
        hl = 0.85 * np.exp(-((self.u - cx) / max(wid, 0.02)) ** 2)  # [W]
        whiten = hl[None, :] * (self.vcore[:, None] + 0.45 * self.vglow[:, None])
        rgb = self.col[None, :, :] * (1 - whiten[..., None]) + whiten[..., None]
        a = self.vprof[:, None] * self.env[None, :]
        a = np.maximum(a, hl[None, :] * self.vglow[:, None] * self.env[None, :] * 0.6) * breath
        layers[0].put(premul(rgb, a), self.x, self.by, alpha)


class GlassScene(Scene):
    def __init__(self, cfg, rect, colour):
        super().__init__(cfg, rect, colour)
        self.th = th = max(3, round(9 * self.k * self.s))
        D = self.D = th * 8
        W_, H_ = self.W, self.H
        D = min(D, W_ // 3, H_ // 3)
        self.strips = []
        cx, cy = W_ / 2, H_ / 2
        for (sx, sy, sw, sh) in ((0, 0, W_, D), (0, H_ - D, W_, D), (0, D, D, H_ - 2 * D), (W_ - D, D, D, H_ - 2 * D)):
            yy, xx = np.mgrid[sy:sy + sh, sx:sx + sw].astype(np.float32)
            d = np.minimum(np.minimum(xx, W_ - 1 - xx), np.minimum(yy, H_ - 1 - yy))
            ang = (np.degrees(np.arctan2(yy - cy, xx - cx)) + 360).astype(np.int32) % 360
            ring = (d < th).astype(np.float32) * 0.95
            g = np.maximum(d - th, 0)
            glow = 0.9 * np.exp(-(g / (th * 1.6)) ** 2) + 0.38 * np.exp(-d / (th * 3.2))
            line = np.exp(-((d - th - 0.5) / 0.9) ** 2) * 0.5  # glass highlight just inside the ring
            self.strips.append((sx, sy, ang, ring, np.where(d < th, 0, glow).astype(np.float32), line.astype(np.float32)[..., None]))

    def frame(self, layers, t, state, lv, alpha):
        speed = 225 if state == "thinking" else 60
        rot = int(t * speed) % 360
        boost = 0.75 + lv * 0.5
        if state == "speaking":
            boost = 0.75 + 0.25 * (0.5 + 0.5 * math.sin(2 * math.pi * t))
        for layer, (sx, sy, ang, ring, glow, line) in zip(layers, self.strips):
            rgb = self.lut[(ang + rot) % 360]
            rgb += (1 - rgb) * line
            a = np.maximum(ring, np.minimum(glow * boost, 1))
            a = np.maximum(a, line[..., 0])
            layer.put(premul(rgb, a), self.x + sx, self.y + sy, alpha)


class JarvisScene(Scene):
    LABELS = {"listening": "LISTENING", "thinking": "THINKING", "speaking": "SPEAKING", "error": "SORRY"}

    def __init__(self, cfg, rect, colour):
        super().__init__(cfg, rect, colour)
        S = self.S = int(300 * self.k * self.s)
        P = self.P = int(34 * self.k * self.s)
        self.box = S + 2 * P
        self.lh = int(S * 0.07 * 1.6) + int(18 * self.s)
        self.wx = self.x + (self.W - self.box) // 2
        self.wy = self.y + int(self.H / 2 - (S + self.lh) * 0.55) - P
        self.layers = self._rings()
        self.core = self._core()
        self.labels = {k: self._label(v) for k, v in self.LABELS.items()}
        self.dim = None
        if cfg.get("look_dim", True):
            self.dim = self._dim()

    def text_anchor(self, bw, bh):
        return self.x + (self.W - bw) // 2, self.wy + self.box + self.lh - self.P // 2 + int(12 * self.s)

    # pre-rendered pieces (drawn at 2x, then reduced, then given a glow)
    def _canvas(self):
        return Image.new("RGBA", (self.box * 2, self.box * 2), (0, 0, 0, 0))

    def _xy(self, r):
        f = self.S * 2 / 200
        o = self.box  # centre at 2x
        return [o - r * f, o - r * f, o + r * f, o + r * f]

    def _finish(self, im, glow=1.0):
        im = im.resize((self.box, self.box), Image.LANCZOS)
        if glow:
            rad = max(2, 7 * self.k * self.s)
            a = im.getchannel("A").filter(ImageFilter.GaussianBlur(rad))
            col = tuple(int(v * 255) for v in self.c)
            g = Image.new("RGBA", im.size, col + (0,))
            g.putalpha(a.point(lambda v: min(255, int(v * 1.6 * glow))))
            im = Image.alpha_composite(g, im)
        return im

    def _rgba(self, c, a):
        return tuple(int(v * 255) for v in c) + (int(a * 255),)

    def _rings(self):
        f = self.S * 2 / 200
        o = self.box
        # r1: ticks
        r1 = self._canvas()
        d = ImageDraw.Draw(r1)
        for i in range(60):
            a = math.radians(i * 6)
            ra = 89 if i % 5 == 0 else 93
            d.line([(o + ra * f * math.cos(a), o + ra * f * math.sin(a)), (o + 97 * f * math.cos(a), o + 97 * f * math.sin(a))],
                   fill=self._rgba(self.c, 0.75), width=max(1, int(1.2 * f)))
        # r2: dashed ring 60 22 8 22
        r2 = self._canvas()
        d = ImageDraw.Draw(r2)
        circ = 2 * math.pi * 80
        pos, pat = 0.0, [(60, True), (22, False), (8, True), (22, False)]
        while pos < circ:
            for ln, on in pat:
                if on and pos < circ:
                    d.arc(self._xy(80), pos / circ * 360, min(pos + ln, circ) / circ * 360,
                          fill=self._rgba(self.c, 0.9), width=max(1, int(3 * f)))
                pos += ln
        # r3: dotted ring + quarter arc
        r3 = self._canvas()
        d = ImageDraw.Draw(r3)
        circ = 2 * math.pi * 66
        pos = 0.0
        while pos < circ:
            d.arc(self._xy(66), pos / circ * 360, (pos + 3) / circ * 360, fill=self._rgba(self.c2, 1), width=max(1, int(1.5 * f)))
            pos += 9
        d.arc(self._xy(70), -90, 0, fill=self._rgba(self.c, 1), width=max(2, int(4 * f)))
        return [self._finish(r1, 0.8), self._finish(r2), self._finish(r3)]

    def _core(self):
        img_path = self.cfg.get("look_image") or ""
        if img_path and os.path.isfile(img_path):
            try:
                pic = Image.open(img_path).convert("RGBA")
                side = int(self.S * 0.62)
                pic = ImageOps.fit(pic, (side, side), Image.LANCZOS)
                mask = Image.new("L", (side * 2, side * 2), 0)
                ImageDraw.Draw(mask).ellipse([0, 0, side * 2 - 1, side * 2 - 1], fill=255)
                pic.putalpha(Image.composite(pic.getchannel("A"), Image.new("L", (side, side), 0),
                                             mask.resize((side, side), Image.LANCZOS)))
                im = Image.new("RGBA", (self.box, self.box), (0, 0, 0, 0))
                im.alpha_composite(pic, ((self.box - side) // 2, (self.box - side) // 2))
                ring = self._canvas()
                ImageDraw.Draw(ring).ellipse(self._xy(31.5), outline=self._rgba(self.c, 1), width=max(2, int(2 * self.S * 2 / 200)))
                ring = self._finish(ring, 2.0)
                return Image.alpha_composite(ring, im)
            except Exception:
                log.exception("look picture")
        im = self._canvas()
        d = ImageDraw.Draw(im)
        f = self.S * 2 / 200
        d.ellipse(self._xy(44), outline=self._rgba(self.c, 0.8), width=max(1, int(2 * f)))
        d.ellipse(self._xy(30), fill=self._rgba(self.c, 0.18))
        d.ellipse(self._xy(16), fill=(255, 255, 255, 230))
        return self._finish(im, 1.3)

    def _label(self, text):
        fs = self.S * 0.07
        fnt = font(fs, bold=True)
        sp = fs * 0.42
        widths = [fnt.getlength(ch) for ch in text]
        tw = int(sum(widths) + sp * (len(text) - 1))
        pad = int(fs)
        im = Image.new("RGBA", (tw + 2 * pad, int(fs * 1.6) + 2 * pad), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        x = pad
        for ch, w in zip(text, widths):
            d.text((x, pad), ch, font=fnt, fill=self._rgba(self.c, 1))
            x += w + sp
        a = im.getchannel("A").filter(ImageFilter.GaussianBlur(max(2, fs * 0.35)))
        g = Image.new("RGBA", im.size, self._rgba(self.c, 0)[:3] + (0,))
        g.putalpha(a)
        return Image.alpha_composite(g, im)

    def _dim(self):
        # radial darkening, computed small and scaled up
        sw, sh = max(2, self.W // 8), max(2, self.H // 8)
        yy, xx = np.mgrid[0:sh, 0:sw].astype(np.float32)
        r = np.hypot(xx - sw / 2, yy - sh / 2) / math.hypot(sw / 2, sh / 2)
        a = np.interp(r, [0, 0.4, 0.75, 1], [0.55, 0.35, 0, 0]).astype(np.float32)
        img = Image.fromarray((a * 255).astype(np.uint8), "L").resize((self.W, self.H), Image.BILINEAR)
        a = np.asarray(img, dtype=np.float32) / 255
        rgb = np.broadcast_to(np.array([0, 8 / 255, 20 / 255], np.float32), a.shape + (3,))
        return premul(rgb, a)

    def frame(self, layers, t, state, lv, alpha):
        if self.dim is not None and not layers[1].shown:
            layers[1].put(self.dim, self.x, self.y, alpha)
        elif self.dim is not None:
            layers[1].blit(alpha)
        fast = state == "thinking"
        im = Image.new("RGBA", (self.box, self.box + self.lh), (0, 0, 0, 0))
        for layer, period, sign in zip(self.layers, (4 if fast else 14, 2.2 if fast else 9, 1.2 if fast else 5), (1, -1, 1)):
            ang = -sign * (t / period * 360 % 360)
            im.alpha_composite(layer.rotate(ang, resample=Image.BILINEAR))
        if state == "speaking":
            sc = 1.01 + 0.11 * math.sin(2 * math.pi * t / 0.9)
        else:
            sc = 0.85 + lv * 0.6 if not self.cfg.get("look_image") else 1 + lv * 0.18
        cs = max(4, int(self.box * sc))
        core = self.core.resize((cs, cs), Image.BILINEAR)
        off = (self.box - cs) // 2
        if off < 0:
            core = core.crop((-off, -off, -off + self.box, -off + self.box))
            off = 0
        im.alpha_composite(core, (off, off))
        lab = self.labels.get(state)
        if lab is not None:
            im.alpha_composite(lab, ((self.box - lab.width) // 2, self.box - self.P + int(4 * self.s)))
        layers[0].put(pil_bgra(im), self.wx, self.wy, alpha)


SCENES = {"jarvis": JarvisScene, "bar": BarScene, "glass": GlassScene}


def bubble(text, scale, colour, max_w):
    """Dark glass text bubble with a coloured glow."""
    fs = 22 * scale
    fnt = font(fs)
    pad_x, pad_y, rad = int(22 * scale), int(12 * scale), int(18 * scale)
    words, lines, cur = text.split(), [], ""
    for w_ in words:
        trial = (cur + " " + w_).strip()
        if fnt.getlength(trial) <= max_w - 2 * pad_x or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w_
    if cur:
        lines.append(cur)
    lines = lines[:4]
    lh = int(fs * 1.35)
    tw = int(max(fnt.getlength(ln) for ln in lines)) if lines else 0
    bw, bh = tw + 2 * pad_x, lh * len(lines) + 2 * pad_y
    m = int(30 * scale)
    im = Image.new("RGBA", (bw + 2 * m, bh + 2 * m), (0, 0, 0, 0))
    sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(sh).rounded_rectangle([m, m + int(6 * scale), m + bw, m + bh + int(6 * scale)], rad, fill=(0, 0, 0, 110))
    sh = sh.filter(ImageFilter.GaussianBlur(14 * scale))
    gl = Image.new("RGBA", im.size, (0, 0, 0, 0))
    ImageDraw.Draw(gl).rounded_rectangle([m, m, m + bw, m + bh], rad, fill=tuple(int(v * 255) for v in colour) + (200,))
    gl = gl.filter(ImageFilter.GaussianBlur(9 * scale))
    im = Image.alpha_composite(Image.alpha_composite(im, sh), gl)
    d = ImageDraw.Draw(im)
    d.rounded_rectangle([m, m, m + bw, m + bh], rad, fill=(20, 24, 36, 228), outline=(255, 255, 255, 44), width=max(1, int(scale)))
    y = m + pad_y + int((lh - fs * 1.2) / 2)
    for ln in lines:
        d.text((m + (bw - fnt.getlength(ln)) / 2, y), ln, font=fnt, fill=(255, 255, 255, 255))
        y += lh
    return im, m


# ------------------------------------------------------------------ the driver thread
class Look:
    def __init__(self, get_level=lambda: 0.0, get_app_hwnd=lambda: None):
        self.get_level = get_level
        self.get_app_hwnd = get_app_hwnd
        self.q = queue.Queue()
        self.cfg = dict(LOOK_DEFAULTS)
        self.thread = threading.Thread(target=self._run, daemon=True, name="look")
        self.thread.start()

    # public, thread-safe
    def configure(self, cfg):
        self.q.put(("cfg", {k: cfg.get(k, v) for k, v in LOOK_DEFAULTS.items()}))

    def set_state(self, state, text=""):
        self.q.put(("state", state, text or ""))

    def stop(self):
        self.q.put(("quit",))

    # thread
    def _run(self):
        try:
            u32.SetThreadDpiAwarenessContext(W.HANDLE(-4))  # per-monitor v2: work in real pixels
        except Exception:
            pass
        hinst = k32.GetModuleHandleW(None)
        self._proc = WNDPROC(lambda h, m, w, l: u32.DefWindowProcW(h, m, w, l))
        wc = WNDCLASSEXW(C.sizeof(WNDCLASSEXW), 0, self._proc, 0, 0, hinst, None, None, None, None, CLASS_NAME, None)
        u32.RegisterClassExW(C.byref(wc))
        self.layers = [Layer(hinst) for _ in range(4)]   # main / dim / strips
        self.text_layer = Layer(hinst)
        self.scene = None
        self.state, self.text, self.shown_text = "idle", "", None
        self.fade, self.t0, self.lv = 0.0, time.time(), 0.0
        msg = W.MSG()
        running = True
        while running:
            while u32.PeekMessageW(C.byref(msg), None, 0, 0, 1):
                u32.TranslateMessage(C.byref(msg))
                u32.DispatchMessageW(C.byref(msg))
            animating = self.scene is not None
            cmds = []
            try:
                cmds.append(self.q.get(timeout=(1 / FPS) if animating else 0.25))
                while True:
                    cmds.append(self.q.get_nowait())
            except queue.Empty:
                pass
            for cmd in cmds:
                if cmd[0] == "quit":
                    running = False
                elif cmd[0] == "cfg":
                    self.cfg = cmd[1]
                    if self.scene is not None:
                        self._build()
                elif cmd[0] == "state":
                    self._on_state(cmd[1], cmd[2])
            if running and self.scene is not None:
                try:
                    self._tick()
                except Exception:
                    log.exception("look frame")
                    self._hide_all()
        for layer in self.layers + [self.text_layer]:
            layer.destroy()

    def _active(self):
        return self.state != "idle" and self.cfg.get("look_style") in SCENES

    def _rect(self):
        if self.cfg.get("look_where") == "app":
            return window_rect(self.get_app_hwnd())
        return monitor_rect()

    def _build(self):
        rect = self._rect()
        if rect is None:
            self.scene = None
            self._hide_all()
            return
        colour = ERROR_COLOR if self.state == "error" else self.cfg.get("look_color")
        self._hide_all()
        self.scene = SCENES[self.cfg["look_style"]](self.cfg, rect, colour)
        self.scene_colour = colour
        self.shown_text = None

    def _on_state(self, state, text):
        was = self._active()
        prev = self.state
        self.state = state
        if state == "listening" and prev != "listening":
            self.t0 = time.time()
        if self._active():
            if not was or self.scene is None or (state == "error") != (self.scene_colour == ERROR_COLOR):
                self._build()
            if self.cfg.get("look_text", True):
                if text:
                    self.text = text
                elif state == "listening":
                    self.text = "Listening…"
                elif state != "speaking":
                    self.text = ""
            else:
                self.text = ""

    def _hide_all(self):
        for layer in self.layers + [self.text_layer]:
            layer.hide()

    def _tick(self):
        target = 1.0 if self._active() else 0.0
        step = 1 / (0.3 * FPS)
        self.fade = min(target, self.fade + step) if target > self.fade else max(target, self.fade - step)
        if self.fade <= 0 and target == 0:
            self.scene = None
            self._hide_all()
            return
        alpha = int(255 * self.fade)
        raw = float(self.get_level() or 0.0) if self.state == "listening" else 0.0
        self.lv += (raw - self.lv) * 0.5
        state = self.state if self.state != "idle" else "listening"
        self.scene.frame(self.layers, time.time() - self.t0, state, self.lv, alpha)
        # text bubble
        if self.text != self.shown_text:
            self.shown_text = self.text
            if self.text:
                sc = self.scene
                im, m = bubble(self.text, sc.s, sc.c, min(sc.W * 0.7, 900 * sc.s))
                bx, by = sc.text_anchor(im.width - 2 * m, im.height - 2 * m)
                self.text_layer.put(pil_bgra(im), bx - m, by - m, alpha)
            else:
                self.text_layer.hide()
        elif self.text_layer.shown:
            self.text_layer.blit(alpha)
