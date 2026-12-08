"""HA Desktop - Home Assistant dashboard window with a voice assistant for Windows.

- Shows a Home Assistant dashboard in its own window (Edge WebView2).
- Listens for "Hey Jarvis" while the PC is plugged in (configurable).
- A floating mic button (and the tray menu) starts a voice request at any time.
- Voice goes to Home Assistant Assist (same pipeline as the other satellites).
"""
import concurrent.futures
import ctypes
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

APP = "HA Desktop"
VERSION = "1.2.0"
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

    # ---- microphone
    def _mic_cb(self, indata, frames, t, status):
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
                self.converse()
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

    def request(self):
        if not self.busy:
            self.trigger.set()

    # ---- Home Assistant Assist pipeline
    def converse(self):
        if self.busy:
            return
        self.busy = True
        try:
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
            msg = {"id": 1, "type": "assist_pipeline/run", "start_stage": "stt",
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
    if (text) { t.textContent = text; t.style.display = 'block'; clearTimeout(hideT);
      hideT = setTimeout(() => t.style.display = 'none', 6000); }
    else if (state === 'listening') { t.textContent = 'Listening…'; t.style.display = 'block'; }
  };
})();
"""

SETUP_HTML = """<!doctype html><html><head><meta charset=utf-8><style>
body{font:15px system-ui,sans-serif;background:#111;color:#eee;margin:0;padding:28px}
h2{margin:0 0 6px} p{color:#aaa;line-height:1.45} label{display:block;margin:16px 0 6px;font-weight:600}
input,select{width:100%;box-sizing:border-box;padding:10px;border-radius:8px;border:1px solid #444;background:#1d1d1d;color:#eee;font-size:15px}
button{margin-top:22px;padding:11px 22px;border:none;border-radius:8px;background:#03a9f4;color:#fff;font-size:15px;cursor:pointer}
#msg{margin-top:14px;color:#ff8a80} ol{color:#bbb;line-height:1.6;padding-left:20px}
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
<button onclick="save()">Save and start</button><div id=msg></div>
<p style="margin-top:26px;font-size:12px;color:#777">HA Desktop %VER% · not affiliated with Home Assistant or the Open Home Foundation.</p>
<script>
document.getElementById('mode').value='%MODE%';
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
  const r = await window.pywebview.api.save(document.getElementById('url').value,
    document.getElementById('dash').value, document.getElementById('tok').value,
    document.getElementById('mode').value, document.getElementById('ww').value,
    document.getElementById('auto').checked);
  document.getElementById('msg').textContent = r || '';
}
</script></body></html>"""


class Api:
    def __init__(self, app):
        self._app = app

    def talk(self):
        self._app.voice.request()

    def discover(self):
        return discover()

    def save(self, url, dash, token, mode, wake_word="hey_jarvis_v0.1", autostart=False):
        return self._app.finish_setup(url, dash, token, mode, wake_word, autostart)


class App:
    def __init__(self):
        self.cfg = load_cfg()
        self.window = None
        self.voice = Voice(self)
        self.api = Api(self)
        self.tray = None
        self.quitting = False
        self.state = ("idle", "")
        self.battery = None

    # ---- state shown in the window and tray
    def set_state(self, state, text=""):
        self.state = (state, text)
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

    def status_text(self):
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
                .replace("%AUTOFIND%", "true" if not reachable(self.cfg["url"]) else "false").replace("Paste token here", tok_hint))

    # ---- window events
    def on_loaded(self):
        try:
            u = self.window.get_current_url() or ""
        except Exception:
            u = ""
        if u.startswith("http"):
            self.window.evaluate_js(OVERLAY_JS)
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
