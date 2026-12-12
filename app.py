"""HA Desktop - Home Assistant dashboard window with a voice assistant for Windows.

- Shows a Home Assistant dashboard in its own window (Edge WebView2).
- Listens for "Hey Jarvis" while the PC is plugged in (configurable).
- A floating mic button (and the tray menu) starts a voice request at any time.
- Voice goes to Home Assistant Assist (same pipeline as the other satellites).
"""
import base64
import concurrent.futures
import ctypes
import html
import ipaddress
import json
import logging
import os
import queue
import socket
import sys
import threading
import time
import urllib.parse

import keyring
import miniaudio
import numpy as np
import pystray
import requests
import sounddevice as sd
import webview
from PIL import Image, ImageDraw
from websockets.sync.client import connect as ws_connect

from look import LOOK_DEFAULTS, LOOK_STYLES, Look

APP = "HA Desktop"
VERSION = "1.5.1"
HERE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
ICON = os.path.join(HERE, "icon.png")
WAKE_WORDS = {  # openWakeWord pre-trained models (downloaded on first use)
    "hey_jarvis_v0.1": "Hey Jarvis",
    "alexa_v0.1": "Alexa",
    "hey_mycroft_v0.1": "Hey Mycroft",
    "hey_rhasspy_v0.1": "Hey Rhasspy",
}
DATA =os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "HADesktop")
CFG_PATH = os.path.join(DATA, "config.json")
MODELS = os.path.join(DATA, "models")
os.makedirs(DATA, exist_ok=True)
logging.basicConfig(
    filename=os.path.join(DATA, "ha-desktop.log"), level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("ha")

DEFAULTS = {
    "url": "http://homeassistant.local:8123",
    "dashboard": "/",
    "wake_mode": "plugged",        # plugged | always | off
    "wake_word": "hey_jarvis_v0.1",
    "wake_threshold": 0.5,
    "input_device": None,
    "start_fullscreen": False,
    "report_battery": True,        # publish this PC's battery to Home Assistant
    **LOOK_DEFAULTS,               # what shows on screen while listening (see look.py)
}
RATE = 16000
CHUNK = 1280  # 80 ms, what openWakeWord expects


# ---- find Home Assistant on the local network
def _is_ha(url):
    try:
        r = requests.get(url + "/manifest.json", timeout=1.5)
        return r.ok and "Home Assistant" in r.text
    except requests.RequestException:
        return False


def _local_subnets():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    nets = []
    for ip in ips:
        a = ipaddress.ip_address(ip)
        if a.is_private and not a.is_loopback and not a.is_link_local:
            n = ipaddress.ip_network(ip + "/24", strict=False)
            if n not in nets:
                nets.append(n)
    return nets


def _port_open(host, port):
    try:
        with socket.create_connection((str(host), port), timeout=0.6):
            return True
    except OSError:
        return False


def discover():
    """Return Home Assistant URLs found on the local network (IP addresses first)."""
    found = []
    ports = (8123, 80, 443)
    hosts = [h for n in _local_subnets() for h in n.hosts()]
    with concurrent.futures.ThreadPoolExecutor(128) as ex:
        jobs = {ex.submit(_port_open, h, p): (h, p) for h in hosts for p in ports}
        candidates = []
        for f in concurrent.futures.as_completed(jobs):
            if f.result():
                h, p = jobs[f]
                scheme = "https" if p == 443 else "http"
                candidates.append(f"{scheme}://{h}" + ("" if p in (80, 443) else f":{p}"))
        candidates += ["http://homeassistant.local:8123", "http://homeassistant.local"]
        checks = {ex.submit(_is_ha, u): u for u in candidates}
        for f in concurrent.futures.as_completed(checks):
            if f.result():
                found.append(checks[f])
    # one entry per server: drop homeassistant.local if its IP was already found
    ips = {urllib.parse.urlsplit(u).hostname for u in found}
    out = []
    for u in sorted(found, key=lambda u: (".local" in u, ipaddress.ip_address(urllib.parse.urlsplit(u).hostname)
                                            if ".local" not in u else 0)):
        host = urllib.parse.urlsplit(u).hostname
        if host.endswith(".local"):
            try:
                if socket.gethostbyname(host) in ips:
                    continue
            except OSError:
                pass
        if not any(urllib.parse.urlsplit(o).hostname == host for o in out):
            out.append(u)
    log.info("discovered %s", out)
    return out


def reachable(url):
    return _is_ha(url.rstrip("/"))


def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        with open(CFG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except FileNotFoundError:
        pass
    return cfg


def save_cfg(cfg):
    with open(CFG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def get_token():
    return keyring.get_password(APP, "token")


def on_mains_power():
    """True when plugged in (or a desktop with no battery)."""
    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_byte), ("BatteryFlag", ctypes.c_byte),
                    ("BatteryLifePercent", ctypes.c_byte), ("SystemStatusFlag", ctypes.c_byte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = SPS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return True
    return s.ACLineStatus != 0  # 1 = online, 255 = unknown (treat as mains)


def battery_status():
    """(percent, charging) for PCs with a battery, else None."""
    class SPS(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                    ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                    ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    s = SPS()
    if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(s)):
        return None
    if s.BatteryFlag & 128 or s.BatteryFlag == 255 or s.BatteryLifePercent > 100:
        return None  # no system battery, or unknown
    charging = bool(s.BatteryFlag & 8) or s.ACLineStatus == 1
    return s.BatteryLifePercent, charging


def pc_slug():
    import re
    return re.sub(r"[^a-z0-9]+", "_", socket.gethostname().lower()).strip("_") or "pc"


RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"


def launch_command():
    if getattr(sys, "frozen", False):
        return f'"{sys.executable}"'
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return f'"{pyw}" "{os.path.abspath(__file__)}"'


def autostart_enabled():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            winreg.QueryValueEx(k, APP)
            return True
    except OSError:
        return False


def set_autostart(on):
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
        if on:
            winreg.SetValueEx(k, APP, 0, winreg.REG_SZ, launch_command())
        else:
            try:
                winreg.DeleteValue(k, APP)
            except OSError:
                pass


def wake_label(cfg):
    return WAKE_WORDS.get(cfg.get("wake_word"), "Hey Jarvis")


def tone(freqs, dur=0.09, vol=0.25):
    out = []
    for f in freqs:
        t = np.arange(int(22050 * dur)) / 22050
        env = np.minimum(1, np.minimum(t, dur - t) * 40)
        out.append(np.sin(2 * np.pi * f * t) * env * vol)
    return np.concatenate(out).astype(np.float32)


BEEP_START = tone([660, 880])
BEEP_END = tone([880, 660])
BEEP_ERR = tone([300, 220], dur=0.15)
ALARM = np.concatenate([tone([988, 1319], dur=0.14, vol=0.35), np.zeros(int(22050 * 0.5), np.float32)])
CHIME = tone([784, 1047], dur=0.12, vol=0.3)


# --------------------------------------------------------------------------- voice
class Voice:
    def __init__(self, app):
        self.app = app
        self.cfg = app.cfg
        self.audio = queue.Queue(maxsize=200)
        self.trigger = threading.Event()
        self.busy = False
        self.oww = None
        self.stream = None
        self.conversation_id = None
        self.stop = False
        self.reload_wake = False
        self.level = 0.0

    # ---- microphone
    def _mic_cb(self, indata, frames, t, status):
        a = np.frombuffer(indata, dtype=np.int16).astype(np.float32)
        rms = float(np.sqrt(np.mean(a * a))) / 32768 if a.size else 0.0
        lv = min(1.0, max(0.0, (20 * np.log10(rms + 1e-9) + 52) / 38))  # -52 dB .. -14 dB -> 0..1
        self.level = max(lv, self.level * 0.75)
        try:
            self.audio.put_nowait(bytes(indata))
        except queue.Full:
            pass

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _load_wakeword(self):
        self.oww = None
        name = self.cfg.get("wake_word") or "hey_jarvis_v0.1"
        if name not in WAKE_WORDS:
            name = "hey_jarvis_v0.1"
        try:
            from openwakeword.model import Model
            from openwakeword.utils import download_models
            os.makedirs(MODELS, exist_ok=True)
            if not os.path.exists(os.path.join(MODELS, name + ".onnx")):
                self.app.set_state("idle", "Downloading wake word…")
                download_models([name], MODELS)
            self.oww = Model(
                wakeword_models=[os.path.join(MODELS, name + ".onnx")],
                inference_framework="onnx",
                melspec_model_path=os.path.join(MODELS, "melspectrogram.onnx"),
                embedding_model_path=os.path.join(MODELS, "embedding_model.onnx"))
            log.info("wake word loaded")
        except Exception:
            log.exception("wake word failed to load")
            self.oww = None

    def wake_active(self):
        mode = self.cfg.get("wake_mode", "plugged")
        if self.oww is None or mode == "off":
            return False
        return mode == "always" or on_mains_power()

    def drain(self):
        while not self.audio.empty():
            try:
                self.audio.get_nowait()
            except queue.Empty:
                break

    def _run(self):
        self._load_wakeword()
        self.stream = sd.RawInputStream(samplerate=RATE, channels=1, dtype="int16",
                                        blocksize=CHUNK, device=self.cfg.get("input_device"),
                                        callback=self._mic_cb)
        self.stream.start()
        self.app.set_state("idle")
        last_active = None
        while not self.stop:
            if self.reload_wake:
                self.reload_wake = False
                self._load_wakeword()
                last_active = None
            if self.trigger.is_set():
                self.trigger.clear()
                followup, self.followup = getattr(self, "followup", False), False
                self.converse(followup=followup)
                continue
            try:
                buf = self.audio.get(timeout=0.2)
            except queue.Empty:
                continue
            active = self.wake_active()
            if active != last_active:
                last_active = active
                self.app.set_state("idle")
                if self.oww:
                    self.oww.reset()
            if not active:
                continue
            pred = self.oww.predict(np.frombuffer(buf, dtype=np.int16))
            score = max(pred.values()) if pred else 0
            if score >= float(self.cfg.get("wake_threshold", 0.5)):
                log.info("wake word %.2f", score)
                self.oww.reset()
                self.converse()

    def request(self, followup=False):
        if self.app.stop_ringing():
            return
        if not self.busy:
            self.followup = followup
            self.trigger.set()

    # ---- Home Assistant Assist pipeline
    def converse(self, followup=False):
        if self.app.stop_ringing():  # the wake word / mic tap silences a finished timer
            self.drain()
            return
        if self.busy:
            return
        self.busy = True
        try:
            sat = self.app.sat
            if not (sat and sat.connected and self._converse_satellite(sat, followup)):
                self._converse()
        except Exception as e:
            log.exception("assist failed")
            self.app.set_state("error", str(e)[:120])
            self.play(BEEP_ERR)
            time.sleep(2)
        finally:
            self.drain()
            if self.oww:
                self.oww.reset()
            self.busy = False
            self.app.set_state("idle")

    def _converse_satellite(self, sat, followup=False):
        """Run the turn as this PC's voice device in Home Assistant. False = not possible, use the plain way."""
        first = True
        while True:
            self.app.set_state("listening")
            self.play(BEEP_START if first and not followup else CHIME)
            self.drain()
            turn = sat.begin_turn(wake_phrase=wake_label(self.cfg) if first and not followup else None)
            if turn is None:
                if first:
                    log.info("satellite turn not accepted; using the plain pipeline")
                    return False
                return True
            first = False
            watcher = threading.Event()
            threading.Thread(target=self._picture_watch, args=(watcher,), daemon=True).start()
            try:
                started = time.time()
                while not turn.stop_audio.is_set() and time.time() - started < 12:
                    try:
                        sat.audio(self.audio.get(timeout=0.1))
                    except queue.Empty:
                        pass
                if not turn.stop_audio.is_set():
                    sat.end_audio()
                self.app.set_state("thinking", turn.heard)
                if not turn.done.wait(60):
                    sat.cancel_turn()
                    raise RuntimeError("Home Assistant didn't answer")
                log.info("satellite heard=%r error=%r", turn.heard, turn.error)
                if turn.error:
                    if not turn.heard:
                        self.app.set_state("error", "Didn't catch that")
                        self.play(BEEP_ERR)
                        time.sleep(1.2)
                        return True
                    raise RuntimeError(turn.error)
                if turn.tts_url:
                    self.play_url(turn.tts_url)
                else:
                    self.play(BEEP_END)
                sat.finished_playing()
            finally:
                time.sleep(1.5)  # let a picture event that's on its way arrive
                watcher.set()
                sat.turn = None
            if not turn.continue_conversation:
                return True

    def _picture_watch(self, stop):
        """While a turn runs, show pictures that Jarvis sends to whoever is talking (not to the Echo)."""
        try:
            token = get_token()
            base = self.cfg["url"].rstrip("/")
            with ws_connect(base.replace("http", "ws", 1) + "/api/websocket", open_timeout=5) as ws:
                json.loads(ws.recv())
                ws.send(json.dumps({"type": "auth", "access_token": token}))
                if json.loads(ws.recv()).get("type") != "auth_ok":
                    return
                ws.send(json.dumps({"id": 1, "type": "subscribe_events", "event_type": "jarvis_show_picture"}))
                while not stop.is_set():
                    try:
                        m = json.loads(ws.recv(timeout=0.3))
                    except TimeoutError:
                        continue
                    if m.get("type") == "event":
                        d = m["event"].get("data") or {}
                        self.app.show_picture(d.get("image", ""), d.get("title", ""), d.get("caption", ""))
        except Exception:
            log.exception("picture watch")

    def play_url(self, url):
        if url.startswith("/"):
            url = self.cfg["url"].rstrip("/") + url
        audio = requests.get(url, timeout=20).content
        self.play_encoded(audio)

    def _converse(self):
        token = get_token()
        if not token:
            raise RuntimeError("No access token set")
        base = self.cfg["url"].rstrip("/")
        ws_url = base.replace("http", "ws", 1) + "/api/websocket"
        self.app.set_state("listening")
        self.play(BEEP_START)
        self.drain()
        with ws_connect(ws_url, open_timeout=5, max_size=None) as ws:
            json.loads(ws.recv())
            ws.send(json.dumps({"type": "auth", "access_token": token}))
            if json.loads(ws.recv()).get("type") != "auth_ok":
                raise RuntimeError("Home Assistant rejected the access token")
            # pictures Jarvis wants to show (scripts show_picture_on_echo / show_camera_on_echo
            # fire this when the Echo isn't the one being spoken to)
            ws.send(json.dumps({"id": 1, "type": "subscribe_events",
                                "event_type": "jarvis_show_picture"}))
            msg = {"id": 2, "type": "assist_pipeline/run", "start_stage": "stt",
                   "end_stage": "tts", "input": {"sample_rate": RATE}, "timeout": 60}
            if self.conversation_id:
                msg["conversation_id"] = self.conversation_id
            ws.send(json.dumps(msg))
            handler = None
            streaming = True
            started = time.time()
            tts_url = None
            heard = reply = ""
            while True:
                # stream mic audio until HA says speech ended
                if streaming and handler is not None:
                    try:
                        while True:
                            ws.send(bytes([handler]) + self.audio.get_nowait())
                    except queue.Empty:
                        pass
                    if time.time() - started > 12:
                        ws.send(bytes([handler]))
                        streaming = False
                try:
                    raw = ws.recv(timeout=0.05)
                except TimeoutError:
                    continue
                m = json.loads(raw)
                if m.get("type") == "result" and not m.get("success"):
                    raise RuntimeError(m.get("error", {}).get("message", "pipeline error"))
                if m.get("type") != "event":
                    continue
                if m.get("id") == 1:  # a picture to show
                    d = m["event"].get("data") or {}
                    self.app.show_picture(d.get("image", ""), d.get("title", ""), d.get("caption", ""))
                    continue
                ev = m["event"]
                et, data = ev.get("type"), ev.get("data") or {}
                if et == "run-start":
                    handler = data.get("runner_data", {}).get("stt_binary_handler_id")
                    started = time.time()
                elif et == "stt-vad-end" and streaming:
                    ws.send(bytes([handler]))
                    streaming = False
                    self.app.set_state("thinking")
                elif et == "stt-end":
                    if streaming:
                        streaming = False
                    heard = (data.get("stt_output") or {}).get("text", "")
                    self.app.set_state("thinking", heard)
                elif et == "intent-end":
                    out = data.get("intent_output") or {}
                    self.conversation_id = out.get("conversation_id")
                    reply = (((out.get("response") or {}).get("speech") or {})
                             .get("plain") or {}).get("speech", "")
                    self.app.set_state("speaking", reply)
                elif et == "tts-end":
                    tts_url = (data.get("tts_output") or {}).get("url")
                elif et == "error":
                    code = data.get("code", "")
                    if code in ("stt-no-text-recognized", "stt-stream-failed"):
                        self.app.set_state("error", "Didn't catch that")
                        self.play(BEEP_ERR)
                        time.sleep(1.2)
                        return
                    raise RuntimeError(data.get("message", code))
                elif et == "run-end":
                    break
        log.info("heard=%r reply=%r", heard, reply)
        if tts_url:
            if tts_url.startswith("/"):
                tts_url = base + tts_url
            audio = requests.get(tts_url, timeout=15).content
            self.play_encoded(audio)
        else:
            self.play(BEEP_END)

    # ---- playback
    def play(self, samples, rate=22050):
        try:
            sd.play(samples, rate)
            sd.wait()
        except Exception:
            log.exception("playback failed")

    def play_encoded(self, data):
        dec = miniaudio.decode(data, output_format=miniaudio.SampleFormat.SIGNED16,
                               nchannels=1, sample_rate=22050)
        pcm = np.frombuffer(dec.samples, dtype=np.int16).astype(np.float32) / 32768
        self.play(pcm, 22050)


# --------------------------------------------------------------------------- UI
OVERLAY_JS = r"""
(function(){
  if (window.__had) return;
  window.__had = true;
  const s = document.createElement('style');
  s.textContent = `
  #had-mic{position:fixed;right:22px;bottom:22px;z-index:2147483647;width:64px;height:64px;border-radius:50%;
    border:none;background:#03a9f4;box-shadow:0 4px 14px rgba(0,0,0,.45);cursor:pointer;display:flex;
    align-items:center;justify-content:center;transition:transform .15s,background .2s}
  #had-mic:active{transform:scale(.92)}
  #had-mic svg{width:30px;height:30px;fill:#fff}
  #had-mic.listening{background:#e53935;animation:hadp 1s infinite}
  #had-mic.thinking{background:#fb8c00}
  #had-mic.speaking{background:#43a047}
  #had-mic.error{background:#757575}
  @keyframes hadp{0%{box-shadow:0 0 0 0 rgba(229,57,53,.6)}100%{box-shadow:0 0 0 22px rgba(229,57,53,0)}}
  #had-bubble{position:fixed;right:98px;bottom:30px;z-index:2147483647;max-width:46vw;padding:10px 16px;
    border-radius:18px;background:rgba(20,20,20,.88);color:#fff;font:16px system-ui,sans-serif;
    display:none;box-shadow:0 4px 14px rgba(0,0,0,.4)}
  #had-ww{position:fixed;right:30px;bottom:92px;z-index:2147483647;font:11px system-ui;color:#fff;
    background:rgba(0,0,0,.55);padding:2px 7px;border-radius:9px}`;
  document.head.appendChild(s);
  const b = document.createElement('button');
  b.id = 'had-mic'; b.title = 'Talk to Home Assistant';
  b.innerHTML = '<svg viewBox="0 0 24 24"><path d="M12 14a3 3 0 0 0 3-3V5a3 3 0 0 0-6 0v6a3 3 0 0 0 3 3zm5-3a5 5 0 0 1-10 0H5a7 7 0 0 0 6 6.92V21h2v-3.08A7 7 0 0 0 19 11h-2z"/></svg>';
  b.onclick = () => window.pywebview && window.pywebview.api.talk();
  const t = document.createElement('div'); t.id = 'had-bubble';
  const w = document.createElement('div'); w.id = 'had-ww';
  document.body.append(b, t, w);
  let hideT;
  window.__hadState = (state, text, wake) => {
    b.className = state === 'idle' ? '' : state;
    w.textContent = wake ? '“' + wake + '” on' : 'Tap to talk';
    if (window.__lookText) { t.style.display = 'none'; return; }  // the listening look shows the text
    if (text) { t.textContent = text; t.style.display = 'block'; clearTimeout(hideT);
      hideT = setTimeout(() => t.style.display = 'none', 6000); }
    else if (state === 'listening') { t.textContent = 'Listening…'; t.style.display = 'block'; }
  };
})();
"""

SETUP_HTML = r"""<!doctype html><html><head><meta charset=utf-8><style>
body{font:15px system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:28px}
h2{margin:0 0 6px} p{color:#aaa;line-height:1.45} label{display:block;margin:16px 0 6px;font-weight:600}
input,select{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #444;background:#1d1d1d;color:#eee;font-size:15px}
button{margin-top:22px;padding:11px 22px;border:none;border-radius:8px;background:#03a9f4;color:#fff;font-size:15px;cursor:pointer}
#msg{margin-top:14px;color:#ff8a80} ol{color:#bbb;line-height:1.6;padding-left:20px}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap} .sm{margin:0;padding:9px 14px;white-space:nowrap} .grey{background:#444}
label.chk{font-weight:400;display:flex;align-items:center;gap:8px;margin:12px 0 0} label.chk input{width:auto;margin:0}
#lcol{width:56px;height:40px;padding:2px;cursor:pointer} #sw button{width:28px;height:28px;border-radius:50%;margin:0 2px;padding:0;border:2px solid #333}
.looks{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-top:12px}
.lk{background:#1d1d1d;border:2px solid #333;border-radius:12px;padding:8px;cursor:pointer;color:#ddd;text-align:center;font-size:13px}
.lk.sel{border-color:#03a9f4;background:#152530} .lk svg{width:100%;height:64px;display:block;margin-bottom:6px;border-radius:6px;background:#0b0c12}
</style></head><body>
<h2>HA Desktop setup</h2>
<p>The voice assistant needs a Home Assistant access token. To make one:</p>
<ol><li>Open Home Assistant → click your name (bottom left) → <b>Security</b> tab.</li>
<li>Under <b>Long-lived access tokens</b> click <b>Create token</b>, name it “HA Desktop”.</li>
<li>Copy it and paste it below. It's stored in Windows Credential Manager.</li></ol>
<label>Home Assistant address</label><div style="display:flex;gap:8px"><input id=url value="%URL%" list=found><button type=button id=findbtn onclick="find()" style="margin:0;white-space:nowrap">Find automatically</button></div><datalist id=found></datalist><div id=fmsg style="margin-top:6px;color:#9ad;font-size:13px"></div>
<label>Dashboard path</label><input id=dash value="%DASH%">
<label>Access token</label><input id=tok type=password placeholder="Paste token here">
<label>Wake word</label>
<select id=ww>%WAKEOPTS%</select>
<label>Listen for the wake word</label>
<select id=mode><option value=plugged>Only when plugged in (tap the mic on battery)</option>
<option value=always>Always</option><option value=off>Never (tap the mic to talk)</option></select>
<label style="font-weight:400"><input id=auto type=checkbox style="width:auto;margin-right:8px" %AUTO%>Start with Windows</label>
<h3 style="margin:30px 0 0;padding-top:18px;border-top:1px solid #333">When the assistant is listening</h3>
<p style="margin:4px 0 0;font-size:13px">What pops up on screen after the wake word (or when you tap the mic).</p>
<div class=looks id=looks></div>
<div id=lopts>
<label>Colour</label>
<div class=row><input id=lcol type=color><span id=sw></span>
<label class=chk><input id=lmulti type=checkbox>Blend in neighbouring colours</label></div>
<label>Size</label><select id=lsize><option value=small>Small</option><option value=medium>Medium</option><option value=large>Large</option></select>
<div id=lbarrow><label>Light bar position</label><select id=lpos><option value=bottom>Bottom of the screen</option><option value=top>Top of the screen</option></select></div>
<div id=ljvrow><label>Picture in the middle (optional)</label>
<div class=row><input id=limg readonly placeholder="Built-in Jarvis rings"><button type=button class=sm onclick="pickImg()">Choose…</button><button type=button class="sm grey" onclick="document.getElementById('limg').value=''">Clear</button></div>
<label class=chk><input id=ldim type=checkbox>Darken the screen behind it</label></div>
<label>Where</label><select id=lwhere><option value=screen>On top of everything (also when the dashboard is closed)</option><option value=app>Only inside the dashboard window</option></select>
<label class=chk><input id=ltext type=checkbox>Show what I said and the reply</label>
</div>
<button type=button class=sm style="background:#7b61ff;margin-top:16px" onclick="preview()">Preview</button>
<div style="height:8px;border-bottom:1px solid #333;margin-bottom:6px"></div>
<button onclick="save()">Save and start</button><div id=msg></div>
<p style="margin-top:26px;font-size:12px;color:#777">HA Desktop %VER% · not affiliated with Home Assistant or the Open Home Foundation.</p>
<script>
document.getElementById('mode').value='%MODE%';
const LOOK=%LOOK%, NAMES={}; '%LOOKOPTS%'.replace(/value="(\w+)">([^<]+)/g,(m,k,v)=>NAMES[k]=v);
const $=id=>document.getElementById(id);
const PIC={jarvis:'<circle cx=50 cy=32 r=20 fill=none stroke=C stroke-width=2 stroke-dasharray="10 4"/><circle cx=50 cy=32 r=12 fill=none stroke=C stroke-width=1.5/><circle cx=50 cy=32 r=5 fill=#fff/>',
  bar:'<rect x=8 y=56 width=84 height=4 rx=2 fill=C style="filter:drop-shadow(0 0 4px C)"/>',
  glass:'<rect x=3 y=3 width=94 height=58 rx=4 fill=none stroke=C stroke-width=3 style="filter:drop-shadow(0 0 4px C)"/>',
  none:'<text x=50 y=37 fill=#666 font-size=10 text-anchor=middle>mic only</text>'};
function drawLooks(){ const c=$('lcol').value;
  $('looks').innerHTML=Object.keys(NAMES).map(k=>'<div class="lk'+(k==$('looks').dataset.v?' sel':'')+'" onclick="pickLook(\''+k+'\')"><svg viewBox="0 0 100 64">'+PIC[k].split('C').join(c)+'</svg>'+NAMES[k]+'</div>').join('');
  const v=$('looks').dataset.v; $('lopts').style.display=v=='none'?'none':'';
  $('lbarrow').style.display=v=='bar'?'':'none'; $('ljvrow').style.display=v=='jarvis'?'':'none'; }
function pickLook(k){ $('looks').dataset.v=k; drawLooks(); }
$('sw').innerHTML=['#2fd0ff','#3a86ff','#7b61ff','#ff3ea5','#ff453a','#ff9f0a','#30d158','#f2f2f7'].map(c=>'<button type=button style="background:'+c+'" onclick="$(\'lcol\').value=\''+c+'\';drawLooks()"></button>').join('');
$('looks').dataset.v=LOOK.look_style; $('lcol').value=LOOK.look_color||'#2fd0ff'; $('lmulti').checked=LOOK.look_multi;
$('lsize').value=LOOK.look_size; $('lpos').value=LOOK.look_bar_pos; $('limg').value=LOOK.look_image; $('ldim').checked=LOOK.look_dim;
$('lwhere').value=LOOK.look_where; $('ltext').checked=LOOK.look_text; $('lcol').oninput=drawLooks; drawLooks();
function look(){ return {look_style:$('looks').dataset.v, look_color:$('lcol').value, look_multi:$('lmulti').checked,
  look_size:$('lsize').value, look_bar_pos:$('lpos').value, look_image:$('limg').value, look_dim:$('ldim').checked,
  look_where:$('lwhere').value, look_text:$('ltext').checked}; }
async function pickImg(){ const p=await window.pywebview.api.pick_image(); if(p) $('limg').value=p; }
function preview(){ window.pywebview.api.preview_look(look()); }
async function find(){
  const b=document.getElementById('findbtn'), m=document.getElementById('fmsg');
  b.disabled=true; m.textContent='Searching your network…';
  const urls = await window.pywebview.api.discover();
  b.disabled=false;
  if(!urls.length){ m.textContent='No Home Assistant found. Type its address instead.'; return; }
  document.getElementById('url').value = urls[0];
  document.getElementById('found').innerHTML = urls.map(u=>'<option value="'+u+'">').join('');
  m.textContent = urls.length==1 ? 'Found Home Assistant at '+urls[0]
                : 'Found '+urls.length+' servers. Using '+urls[0]+' (click the box to pick another).';
}
window.addEventListener('pywebviewready', ()=>{ if(%AUTOFIND%) find(); });
async function save(){
  await window.pywebview.api.set_look(look());
  const r = await window.pywebview.api.save(document.getElementById('url').value,
    document.getElementById('dash').value, document.getElementById('tok').value,
    document.getElementById('mode').value, document.getElementById('ww').value,
    document.getElementById('auto').checked);
  document.getElementById('msg').textContent = r || '';
}
</script></body></html>"""



PICTURE_HTML = r"""<!doctype html><html><head><meta charset=utf-8><style>
html,body{margin:0;height:100%;background:#000;color:#fff;overflow:hidden;cursor:pointer;
  font-family:-apple-system,"SF Pro Display","Segoe UI Variable Display","Segoe UI",sans-serif}
body{background:radial-gradient(120% 70% at 50% 120%,rgba(10,132,255,.25),rgba(0,0,0,0) 60%),#000;
  box-sizing:border-box;padding:clamp(22px,3vh,60px) clamp(30px,3vw,80px) clamp(20px,2.6vh,50px);display:grid;grid-template-rows:auto 1fr auto;row-gap:18px}
.hdr{display:flex;align-items:center;gap:10px;font-size:13px;font-weight:600;letter-spacing:.32em;color:rgba(255,255,255,.7)}
.dot{width:9px;height:9px;border-radius:50%;background:#0a84ff;box-shadow:0 0 10px #0a84ff}
.x{margin-left:auto;width:30px;height:30px;border-radius:50%;background:#1c1c1e;color:#8e8e93;display:flex;
  align-items:center;justify-content:center;font-size:17px;letter-spacing:0}
.main{display:grid;grid-template-columns:%COLS%;column-gap:30px;min-height:0;align-items:center;animation:in .4s ease-out both}
img{width:100%;height:100%;object-fit:contain;border-radius:18px;min-height:0}
h1{margin:0 0 .4em;font-size:clamp(28px,3.2vw,72px);font-weight:700;letter-spacing:-.01em}
p{margin:0;font-size:clamp(17px,1.7vw,38px);line-height:1.4;color:rgba(235,235,245,.78)}
.bar{height:4px;border-radius:2px;background:linear-gradient(90deg,#0a84ff,#64d2ff);box-shadow:0 0 14px rgba(10,132,255,.8);
  transform-origin:left;animation:t %SECS%s linear both}
@keyframes t{from{transform:scaleX(1)}to{transform:scaleX(0)}}
@keyframes in{from{opacity:0;transform:translateY(10px)}to{opacity:1;transform:none}}
</style></head><body onclick="window.pywebview&&window.pywebview.api.close()">
<div class=hdr><span class=dot></span>JARVIS<span class=x>&#x2715;</span></div>
<div class=main><img src="%SRC%"><div><h1>%TITLE%</h1><p>%CAPTION%</p></div></div>
<div class=bar></div></body></html>"""


class PictureApi:
    def __init__(self, app):
        self._app = app

    def close(self):
        self._app.close_picture()


class Api:
    def __init__(self, app):
        self._app = app

    def talk(self):
        self._app.voice.request()

    def discover(self):
        return discover()

    def save(self, url, dash, token, mode, wake_word="hey_jarvis_v0.1", autostart=False):
        return self._app.finish_setup(url, dash, token, mode, wake_word, autostart)

    def set_look(self, look):
        self._app.set_look(look)

    def preview_look(self, look):
        self._app.preview_look(self._app.clean_look(look))

    def pick_image(self):
        r = self._app.window.create_file_dialog(
            webview.FileDialog.OPEN, file_types=("Pictures (*.png;*.jpg;*.jpeg;*.gif;*.webp;*.svg)", "All files (*.*)"))
        return r[0] if r else ""

    def open_url(self, url):
        """Open a home-network device page in Edge, in front of the dashboard."""
        return self._app.open_in_edge(url)


class App:
    def __init__(self):
        self.cfg = load_cfg()
        self.window = None
        self.voice = Voice(self)
        self.look = Look(get_level=lambda: self.voice.level, get_app_hwnd=self.main_hwnd)
        self.look.configure(self.cfg)
        self.previewing = False
        self.api = Api(self)
        self.tray = None
        self.quitting = False
        self.state = ("idle", "")
        self.battery = None
        self.pic_window = None
        self.pic_timer = None
        self.pic_lock = threading.Lock()
        self.sat = None            # this PC as a Home Assistant voice device (satellite.py)
        self.timers = {}           # timer_id -> latest timer event from Home Assistant
        self.ringing = threading.Event()

    # ---- state shown in the window and tray
    def set_state(self, state, text=""):
        self.state = (state, text)
        if not self.previewing:
            self.look.set_state(state, text)
        wake = wake_label(self.cfg) if self.voice.wake_active() else False
        if self.window:
            try:
                self.window.evaluate_js(
                    f"window.__hadState && window.__hadState({json.dumps(state)},"
                    f"{json.dumps(text)},{json.dumps(wake)})")
            except Exception:
                pass
        if self.tray:
            self.tray.title = f"{APP} – {self.status_text()}"

    # ---- this PC as a Home Assistant voice device
    def device_names(self):
        """(node name, friendly name) shown in Home Assistant. 'Surface Jarvis' on a Surface."""
        import re
        friendly = (self.cfg.get("device_name") or "").strip()
        if not friendly:
            host = socket.gethostname()
            model = ""
            try:
                import winreg
                with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DESCRIPTION\System\BIOS") as k:
                    model = " ".join(str(winreg.QueryValueEx(k, v)[0]) for v in
                                     ("SystemManufacturer", "SystemProductName"))
            except OSError:
                pass
            if "surface" in (host + " " + model).lower():
                friendly = "Surface Jarvis"
            elif battery_status() is not None:
                friendly = "Laptop Jarvis"
            else:
                friendly = f"{host.title()} Jarvis"
        node = re.sub(r"[^a-z0-9]+", "-", friendly.lower()).strip("-") or "ha-desktop"
        return node, friendly

    def start_satellite(self):
        if not self.cfg.get("voice_device", True):
            return
        try:
            from satellite import Satellite, default_mac
            node, friendly = self.device_names()
            self.sat = Satellite(node, friendly, self.cfg.get("device_mac") or default_mac(), VERSION,
                                 self.on_satellite, WAKE_WORDS, self.cfg.get("wake_word") or "hey_jarvis_v0.1")
            self.sat.start()
        except Exception:
            log.exception("voice device could not start (another program may be using port 6053)")
            self.sat = None

    def on_satellite(self, kind, data):
        """Events from Home Assistant through the voice device connection (network thread)."""
        if kind == "connection":
            if self.tray:
                self.tray.title = f"{APP} – {self.status_text()}"
        elif kind == "pipeline":
            ev, d = data["event"], data["data"]
            if ev == "stt_end" and d.get("text"):
                self.set_state("thinking", d["text"])
            elif ev == "tts_start" and d.get("text"):
                self.set_state("speaking", d["text"])
        elif kind == "timer":
            self.on_timer(data)
        elif kind == "announce":
            threading.Thread(target=self.announce, args=(data,), daemon=True).start()
        elif kind == "wake_word":
            wid = data.get("id")
            if wid in WAKE_WORDS and wid != self.cfg.get("wake_word"):
                self.cfg["wake_word"] = wid
                save_cfg(self.cfg)
                self.voice.reload_wake = True
                if self.tray:
                    self.tray.update_menu()

    @staticmethod
    def _mmss(sec):
        sec = max(0, int(sec))
        h, rest = divmod(sec, 3600)
        return f"{h}:{rest // 60:02d}:{rest % 60:02d}" if h else f"{rest // 60}:{rest % 60:02d}"

    def on_timer(self, t):
        name = t.get("name") or "Timer"
        if t["event"] == "cancelled":
            self.timers.pop(t["id"], None)
            self.set_state("idle", f"{name} cancelled")
        elif t["event"] == "finished":
            self.timers.pop(t["id"], None)
            threading.Thread(target=self.ring, args=(name,), daemon=True).start()
        else:
            self.timers[t["id"]] = t
            if t["event"] == "started":
                self.set_state("idle", f"{name} timer: {self._mmss(t['left'])} left")
        log.info("timer %s %r %ss left", t["event"], name, t.get("left"))

    def timer_lines(self):
        now = time.monotonic()
        out = []
        for t in self.timers.values():
            left = t["left"] - (now - t["at"]) if t.get("active") else t["left"]
            out.append(f"{t.get('name') or 'Timer'}: {self._mmss(left)}" + ("" if t.get("active") else " (paused)"))
        return out

    def ring(self, name):
        """A finished timer rings until the wake word, a mic tap or 5 minutes."""
        self.ringing.set()
        log.info("timer %r ringing", name)
        end = time.time() + 300
        while self.ringing.is_set() and time.time() < end:
            self.set_state("speaking", f"{name} timer is done – say “{wake_label(self.cfg)}” or tap the mic to stop")
            try:
                sd.play(ALARM, 22050)
                sd.wait()
            except Exception:
                log.exception("alarm")
                break
        self.ringing.clear()
        self.set_state("idle")

    def stop_ringing(self):
        if self.ringing.is_set():
            self.ringing.clear()
            try:
                sd.stop()
            except Exception:
                pass
            return True
        return False

    def announce(self, a):
        """Home Assistant asked this PC to say something (assist_satellite.announce / start conversation)."""
        try:
            self.set_state("speaking", a.get("text") or "Announcement")
            if a.get("preannounce"):
                self.voice.play_url(a["preannounce"])
            if a.get("media"):
                self.voice.play_url(a["media"])
        except Exception:
            log.exception("announcement")
        finally:
            if self.sat:
                self.sat.finished_playing()
            self.set_state("idle")
        if a.get("start_conversation"):
            self.voice.request(followup=True)

    # ---- pictures Jarvis shows (camera snapshots, Wikipedia photos)
    PIC_SECONDS = 30

    def show_picture(self, image, title="", caption=""):
        threading.Thread(target=self._show_picture, args=(image, title, caption), daemon=True).start()

    def _show_picture(self, image, title, caption):
        try:
            if image.startswith("/"):
                image = self.cfg["url"].rstrip("/") + image
            if urllib.parse.urlparse(image).scheme not in ("http", "https"):
                raise ValueError("not a web address")
            r = requests.get(image, timeout=15, headers={"User-Agent": f"HADesktop/{VERSION}"})
            r.raise_for_status()
            ctype = r.headers.get("Content-Type", "image/jpeg").split(";")[0].strip()
            if not ctype.startswith("image/"):
                raise ValueError(f"not a picture ({ctype})")
            src = f"data:{ctype};base64,{base64.b64encode(r.content).decode()}"
        except Exception:
            log.exception("picture %r could not be loaded", image[:120])
            return
        camera = title.endswith(" camera")
        page = (PICTURE_HTML.replace("%COLS%", "68% 1fr" if camera else "52% 1fr")
                .replace("%SECS%", str(self.PIC_SECONDS)).replace("%SRC%", src)
                .replace("%TITLE%", html.escape(title)).replace("%CAPTION%", html.escape(caption)))
        mon_w, mon_h, fills = self._screen_info()
        # pywebview sizes are in scaled (logical) pixels, so this stays on screen at 150-200 % scaling
        w = min(1180, int(mon_w * 0.66))
        h = min(int(w * 0.56), int(mon_h * 0.8))
        # full screen where the app is used as a wall panel: started full screen, or its
        # window fills the screen (maximised / full screen). picture_fullscreen overrides.
        full = self.cfg.get("picture_fullscreen")
        if full is None:
            full = bool(self.cfg.get("start_fullscreen")) or fills
        log.info("picture: screen %dx%d, app window fills it: %s, full screen: %s",
                 mon_w, mon_h, fills, full)
        self.close_picture()
        with self.pic_lock:
            self.pic_window = webview.create_window(
                "Jarvis", html=page, js_api=PictureApi(self), width=w, height=h,
                fullscreen=bool(full), frameless=True, on_top=True, resizable=False, focus=False,
                background_color="#000000")
            self.pic_timer = threading.Timer(self.PIC_SECONDS, self.close_picture)
            self.pic_timer.daemon = True
            self.pic_timer.start()
        log.info("showing picture %r", title)

    def _screen_info(self):
        """(width, height) of the app window's screen in logical pixels, and whether the
        app window covers that screen (maximised or full screen; a hidden window doesn't count)."""
        u32 = ctypes.windll.user32

        class RECT(ctypes.Structure):
            _fields_ = [("l", ctypes.c_long), ("t", ctypes.c_long), ("r", ctypes.c_long), ("b", ctypes.c_long)]

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", RECT), ("rcWork", RECT), ("dwFlags", ctypes.c_ulong)]

        try:
            hwnd = self.main_hwnd()
            mon = u32.MonitorFromWindow(hwnd or 0, 1)  # MONITOR_DEFAULTTOPRIMARY
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            u32.GetMonitorInfoW(mon, ctypes.byref(mi))
            dpi = 96
            try:
                dpi = u32.GetDpiForWindow(hwnd) if hwnd else u32.GetDpiForSystem()
            except Exception:
                pass
            scale = (dpi or 96) / 96
            m, wk = mi.rcMonitor, mi.rcWork
            fills = False
            if hwnd and u32.IsWindowVisible(hwnd) and not u32.IsIconic(hwnd):
                r = RECT()
                u32.GetWindowRect(hwnd, ctypes.byref(r))
                # maximised windows overhang the work area by a few pixels
                fills = bool(u32.IsZoomed(hwnd)) or (
                    r.l <= wk.l + 16 and r.t <= wk.t + 16 and r.r >= wk.r - 16 and r.b >= wk.b - 16)
            return int((m.r - m.l) / scale), int((m.b - m.t) / scale), fills
        except Exception:
            log.exception("screen info")
            return 1280, 800, False

    def close_picture(self):
        with self.pic_lock:
            win, self.pic_window = self.pic_window, None
            if self.pic_timer:
                self.pic_timer.cancel()
                self.pic_timer = None
        if win:
            try:
                win.destroy()
            except Exception:
                pass

    def status_text(self):
        extra = ""
        if self.sat is not None:
            extra = " · HA voice device connected" if self.sat.connected else " · HA voice device waiting"
        return self._status_text() + extra

    def _status_text(self):
        if self.voice.oww is None:
            return "tap mic to talk"
        mode = self.cfg.get("wake_mode")
        if mode == "off":
            return "wake word off"
        if self.voice.wake_active():
            return f"listening for “{wake_label(self.cfg)}”"
        return "on battery – tap mic to talk"

    def dashboard_url(self):
        return self.cfg["url"].rstrip("/") + "/" + self.cfg["dashboard"].lstrip("/")

    # ---- listening look
    def clean_look(self, look):
        out = {}
        for k, v in LOOK_DEFAULTS.items():
            x = (look or {}).get(k, self.cfg.get(k, v))
            out[k] = bool(x) if isinstance(v, bool) else str(x or "")
        if out["look_style"] not in LOOK_STYLES:
            out["look_style"] = "jarvis"
        return out

    def set_look(self, look):
        self.cfg.update(self.clean_look(look))
        save_cfg(self.cfg)
        self.look.configure(self.cfg)
        self.push_look_flag()
        if self.tray:
            self.tray.update_menu()

    def push_look_flag(self):
        """Tell the dashboard page whether the listening look shows the text (then its own bubble stays hidden)."""
        on = self.cfg.get("look_style") != "none" and bool(self.cfg.get("look_text", True))
        if self.window:
            try:
                self.window.evaluate_js(f"window.__lookText={json.dumps(on)}")
            except Exception:
                pass

    # ---- links from the dashboard (Connected devices "Open" buttons)
    def open_in_edge(self, url):
        try:
            u = urllib.parse.urlsplit(str(url))
            host = u.hostname or ""
            if u.scheme not in ("http", "https") or not host:
                return "refused"
            try:
                ip = ipaddress.ip_address(host)
                local = ip.is_private or ip.is_loopback
            except ValueError:
                local = host.endswith(".local") or host.endswith(".home") or host == "localhost"
            if not local:
                return "refused"
            clean = urllib.parse.urlunsplit((u.scheme, u.netloc, u.path or "/", u.query, ""))
            # Let the browser we start take the foreground (we are the foreground app right now).
            ctypes.windll.user32.AllowSetForegroundWindow(-1)  # ASFW_ANY
            if self.window and self.cfg.get("start_fullscreen"):
                try:
                    self.window.minimize()
                except Exception:
                    pass
            edge = None
            for base in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                         os.environ.get("LOCALAPPDATA")):
                p = base and os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
                if p and os.path.exists(p):
                    edge = p
                    break
            import subprocess
            if edge:
                subprocess.Popen([edge, "--new-window", clean], close_fds=True)
            else:
                os.startfile(clean)
            log.info("Opened %s in the browser", clean)
            return "ok"
        except Exception:
            log.exception("open_in_edge")
            return "error"

    def main_hwnd(self):
        try:
            return int(self.window.native.Handle.ToInt64())
        except Exception:
            return None

    def preview_look(self, look):
        """Short demo of a look (settings page / tray)."""
        if self.voice.busy or self.previewing:
            return

        def run():
            self.previewing = True
            self.look.configure(look)
            try:
                self.look.set_state("listening")
                t0 = time.time()
                while time.time() - t0 < 2.6:  # fake a voice so the look moves
                    self.voice.level = max(self.voice.level, 0.35 + 0.45 * abs(np.sin((time.time() - t0) * 5)))
                    time.sleep(0.07)
                self.look.set_state("thinking", "Turn on the bedroom light")
                time.sleep(1.6)
                self.look.set_state("speaking", "Done, the bedroom light is on.")
                time.sleep(2.4)
            finally:
                self.look.set_state("idle")
                self.look.configure(self.cfg)
                self.previewing = False
        threading.Thread(target=run, daemon=True).start()

    # ---- setup
    def finish_setup(self, url, dash, token, mode, wake_word, autostart):
        url = url.strip().rstrip("/")
        if not url.startswith(("http://", "https://")):
            url = "http://" + url
        token = token.strip() or (get_token() or "")
        if not token:
            return "Paste the access token first."
        try:
            r = requests.get(url + "/api/", headers={"Authorization": "Bearer " + token}, timeout=6)
            if r.status_code == 401:
                return "Home Assistant rejected that token."
            r.raise_for_status()
        except requests.RequestException as e:
            return f"Couldn't reach Home Assistant: {e}"
        keyring.set_password(APP, "token", token)
        if wake_word != self.cfg.get("wake_word"):
            self.voice.reload_wake = True
        self.cfg.update(url=url, dashboard=dash.strip() or "/", wake_mode=mode, wake_word=wake_word)
        save_cfg(self.cfg)
        try:
            set_autostart(bool(autostart))
        except OSError:
            log.exception("autostart")
        self.window.load_url(self.dashboard_url())
        self.window.set_title("Home Assistant")
        return ""

    def setup_html(self):
        opts = "".join(
            f'<option value="{k}"{" selected" if k == self.cfg.get("wake_word") else ""}>{v}</option>'
            for k, v in WAKE_WORDS.items())
        tok_hint = "Leave blank to keep the saved token" if get_token() else "Paste token here"
        return (SETUP_HTML.replace("%URL%", self.cfg["url"]).replace("%DASH%", self.cfg["dashboard"])
                .replace("%MODE%", self.cfg["wake_mode"]).replace("%WAKEOPTS%", opts)
                .replace("%AUTO%", "checked" if autostart_enabled() else "")
                .replace("%VER%", VERSION)
                .replace("%LOOKOPTS%", "".join(f'<option value="{k}">{v}</option>' for k, v in LOOK_STYLES.items()))
                .replace("%LOOK%", json.dumps(self.clean_look({})))
                .replace("%AUTOFIND%", "true" if not reachable(self.cfg["url"]) else "false").replace("Paste token here", tok_hint))

    # ---- window events
    def on_loaded(self):
        try:
            u = self.window.get_current_url() or ""
        except Exception:
            u = ""
        if u.startswith("http"):
            self.window.evaluate_js(OVERLAY_JS)
            self.push_look_flag()
            self.set_state(*self.state)
            self.push_battery()

    def on_closing(self):
        if self.quitting:
            return True
        self.window.hide()
        return False

    # ---- tray
    def build_tray(self):
        try:
            img = Image.open(ICON)
        except OSError:
            img = Image.new("RGBA", (64, 64), (3, 169, 244, 255))

        def setword(w):
            def f(icon, item):
                self.cfg["wake_word"] = w
                save_cfg(self.cfg)
                self.voice.reload_wake = True
            return f

        def toggle_battery(icon, item):
            self.cfg["report_battery"] = not self.cfg.get("report_battery", True)
            save_cfg(self.cfg)

        def toggle_auto(icon, item):
            set_autostart(not autostart_enabled())

        def setmode(m):
            def f(icon, item):
                self.cfg["wake_mode"] = m
                save_cfg(self.cfg)
                self.set_state("idle")
            return f

        def checked(m):
            return lambda item: self.cfg.get("wake_mode") == m

        menu = pystray.Menu(
            pystray.MenuItem("Show dashboard", lambda i, it: self.show(), default=True),
            pystray.MenuItem("Talk now", lambda i, it: self.voice.request()),
            pystray.MenuItem("Listen for wake word", pystray.Menu(
                pystray.MenuItem("Only when plugged in", setmode("plugged"), checked=checked("plugged"), radio=True),
                pystray.MenuItem("Always", setmode("always"), checked=checked("always"), radio=True),
                pystray.MenuItem("Never", setmode("off"), checked=checked("off"), radio=True))),
            pystray.MenuItem("Wake word", pystray.Menu(*[
                pystray.MenuItem(label, setword(k), radio=True,
                                 checked=(lambda kk: lambda item: self.cfg.get("wake_word") == kk)(k))
                for k, label in WAKE_WORDS.items()])),
            pystray.MenuItem("When listening, show", pystray.Menu(*[
                pystray.MenuItem(label, (lambda kk: lambda i, it: self.set_look({"look_style": kk}))(k), radio=True,
                                 checked=(lambda kk: lambda item: self.cfg.get("look_style") == kk)(k))
                for k, label in LOOK_STYLES.items()] + [
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("Preview", lambda i, it: self.preview_look(self.clean_look({}))),
                pystray.MenuItem("More options…", lambda i, it: self.open_setup())])),
            pystray.MenuItem("Full screen", lambda i, it: self.window.toggle_fullscreen()),
            pystray.MenuItem("Reload", lambda i, it: self.window.load_url(self.dashboard_url())),
            pystray.MenuItem("Start with Windows", toggle_auto, checked=lambda item: autostart_enabled()),
            pystray.MenuItem("Share battery with Home Assistant", toggle_battery,
                             checked=lambda item: self.cfg.get("report_battery", True),
                             visible=battery_status() is not None),
            pystray.MenuItem("Settings", lambda i, it: self.open_setup()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quit", lambda i, it: self.quit()))
        self.tray = pystray.Icon("ha-desktop", img, APP, menu)
        self.tray.run_detached()

    def show(self):
        self.window.show()
        self.window.restore()

    def open_setup(self):
        self.show()
        self.window.load_html(self.setup_html())

    def quit(self):
        self.quitting = True
        self.voice.stop = True
        if self.tray:
            self.tray.stop()
        self.look.stop()
        self.window.destroy()

    def battery_reporter(self):
        """Publish the battery to Home Assistant and to the dashboard page (window.hadBattery)."""
        slug, host = pc_slug(), socket.gethostname()
        last, last_post = None, 0.0
        while not self.quitting:
            st = battery_status()
            if st and self.cfg.get("report_battery", True):
                level, charging = st
                self.battery = {"level": level, "charging": charging,
                                "entity": f"sensor.{slug}_battery", "name": host}
                self.push_battery()
                if st != last or time.time() - last_post > 60:
                    try:
                        self._post_battery(slug, host, level, charging)
                        last, last_post = st, time.time()
                    except requests.RequestException as e:
                        log.info("battery post failed: %s", e)
            else:
                self.battery = None
            time.sleep(15)

    def _post_battery(self, slug, host, level, charging):
        token = get_token()
        if not token:
            return
        hdr = {"Authorization": "Bearer " + token}
        base = self.cfg["url"].rstrip("/") + "/api/states/"
        requests.post(base + f"sensor.{slug}_battery", headers=hdr, timeout=6, json={
            "state": level, "attributes": {
                "friendly_name": f"{host} battery", "device_class": "battery",
                "unit_of_measurement": "%", "state_class": "measurement",
                "charging": charging, "source": APP}}).raise_for_status()
        requests.post(base + f"binary_sensor.{slug}_charging", headers=hdr, timeout=6, json={
            "state": "on" if charging else "off", "attributes": {
                "friendly_name": f"{host} charging", "device_class": "battery_charging",
                "source": APP}}).raise_for_status()

    def push_battery(self):
        if not self.window:
            return
        b = self.battery
        js = ("window.hadBattery=" + (json.dumps(dict(b)) [:-1] + ",\"t\":Date.now()}" if b else "null") + ";")
        try:
            self.window.evaluate_js(js)
        except Exception:
            pass

    def power_watch(self):
        last = None
        while not self.quitting:
            now = self.voice.wake_active()
            if now != last:
                last = now
                if not self.voice.busy:
                    self.set_state("idle")
            time.sleep(5)

    def relocate(self):
        """If the saved address stopped working (e.g. new IP), look for Home Assistant again."""
        if reachable(self.cfg["url"]):
            return
        token = get_token()
        for url in discover():
            try:
                r = requests.get(url + "/api/", headers={"Authorization": "Bearer " + token}, timeout=4)
            except requests.RequestException:
                continue
            if r.ok:
                log.info("Home Assistant moved: %s -> %s", self.cfg["url"], url)
                self.cfg["url"] = url
                save_cfg(self.cfg)
                return

    def run(self):
        first = not get_token()
        if not first:
            try:
                self.relocate()
            except Exception:
                log.exception("relocate")
        self.window = webview.create_window(
            "Home Assistant" if not first else "HA Desktop setup",
            url=None if first else self.dashboard_url(),
            html=self.setup_html() if first else None,
            js_api=self.api, width=1280, height=820, min_size=(480, 360),
            fullscreen=bool(self.cfg.get("start_fullscreen")), background_color="#111111")
        self.window.events.loaded += self.on_loaded
        self.window.events.closing += self.on_closing

        def started():
            self.build_tray()
            self.start_satellite()
            self.voice.start()
            threading.Thread(target=self.power_watch, daemon=True).start()
            threading.Thread(target=self.battery_reporter, daemon=True).start()

        webview.start(started, private_mode=False,
                      storage_path=os.path.join(DATA, "webview"), gui="edgechromium")


if __name__ == "__main__":
    # single instance
    mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "HADesktopSingleInstance")
    if ctypes.windll.kernel32.GetLastError() == 183:
        sys.exit(0)
    App().run()
