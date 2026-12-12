"""Make this PC a Home Assistant voice satellite (like the Echo), over the ESPHome native API.

Home Assistant connects to us on TCP 6053 (found by mDNS, like any ESPHome device). We then:
- start voice turns with the device's identity (so voice ID, follow-ups and "this device" work),
- stream the microphone to HA and play back its spoken answers,
- receive timers (started / updated / cancelled / finished) and announcements.

Plain-text API (no encryption), one Home Assistant client at a time. The wake word stays local
(openWakeWord in app.py); this module only runs the conversation once it has fired.
"""
import asyncio
import logging
import socket
import threading
import time
import uuid

from aioesphomeapi import api_pb2 as pb
from aioesphomeapi.core import MESSAGE_TYPE_TO_PROTO

log = logging.getLogger("ha.satellite")

PORT = 6053
TYPE_OF = {cls: num for num, cls in MESSAGE_TYPE_TO_PROTO.items()}

# VoiceAssistantFeature flags (aioesphomeapi.model)
F_VOICE, F_API_AUDIO, F_TIMERS, F_ANNOUNCE, F_START_CONV = 1, 4, 8, 16, 32
E = {v.number: v.name.replace("VOICE_ASSISTANT_", "").lower()
     for v in pb.DESCRIPTOR.enum_types_by_name["VoiceAssistantEvent"].values}
TIMER_EVENTS = {0: "started", 1: "updated", 2: "cancelled", 3: "finished"}


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


async def _read_varint(reader):
    shift = result = 0
    while True:
        b = (await reader.readexactly(1))[0]
        result |= (b & 0x7F) << shift
        if not b & 0x80:
            return result
        shift += 7


def default_mac():
    n = uuid.getnode()
    return ":".join(f"{(n >> s) & 0xFF:02x}" for s in range(40, -8, -8))


class Turn:
    """One voice request in progress, shared between the voice thread and the network loop."""

    def __init__(self):
        self.accepted = threading.Event()   # HA answered our VoiceAssistantRequest
        self.refused = False
        self.stop_audio = threading.Event()  # HA heard the end of speech
        self.done = threading.Event()        # run-end / error
        self.events = []                     # (name, data) in arrival order
        self.lock = threading.Lock()
        self.tts_url = None
        self.heard = ""
        self.reply = ""
        self.conversation_id = None
        self.continue_conversation = False
        self.error = None


class Satellite:
    def __init__(self, name, friendly_name, mac, version, on_event, wake_words, active_wake_word):
        self.name = name                    # ESPHome node name, e.g. "surface-jarvis"
        self.friendly_name = friendly_name  # shown in Home Assistant, e.g. "Surface Jarvis"
        self.mac = mac
        self.version = version
        self.on_event = on_event            # callback(kind, data) on the network thread
        self.wake_words = wake_words        # {id: label}
        self.active_wake_word = active_wake_word
        self.loop = None
        self.writer = None
        self.voice_subscribed = False
        self.turn = None
        self.zc = None
        self.ready = threading.Event()

    # ------------------------------------------------------------------ public (any thread)
    @property
    def connected(self):
        return self.writer is not None and self.voice_subscribed

    def start(self):
        threading.Thread(target=self._thread, name="satellite", daemon=True).start()
        self.ready.wait(5)

    def send(self, msg):
        """Queue a message to Home Assistant (thread-safe)."""
        if self.loop and self.writer:
            self.loop.call_soon_threadsafe(self._write, msg)

    def begin_turn(self, conversation_id=None, wake_phrase=None):
        """Ask HA to start a voice turn. Returns the Turn, or None if HA isn't connected/refused."""
        if not self.connected:
            return None
        turn = Turn()
        self.turn = turn
        self.send(pb.VoiceAssistantRequest(
            start=True, conversation_id=conversation_id or "", flags=0,
            audio_settings=pb.VoiceAssistantAudioSettings(
                noise_suppression_level=0, auto_gain=0, volume_multiplier=1.0),
            wake_word_phrase=wake_phrase or ""))
        if not turn.accepted.wait(5) or turn.refused:
            self.turn = None
            return None
        return turn

    def audio(self, chunk):
        self.send(pb.VoiceAssistantAudio(data=chunk))

    def end_audio(self):
        self.send(pb.VoiceAssistantAudio(end=True))

    def cancel_turn(self):
        if self.turn:
            self.send(pb.VoiceAssistantRequest(start=False))
            self.turn.done.set()
            self.turn = None

    def finished_playing(self):
        """Tell HA the spoken answer / announcement has finished playing."""
        self.send(pb.VoiceAssistantAnnounceFinished(success=True))

    def set_wake_word(self, wake_id):
        self.active_wake_word = wake_id

    # ------------------------------------------------------------------ network thread
    def _thread(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        try:
            self.loop.run_until_complete(self._serve())
        except Exception:
            log.exception("satellite server stopped")

    async def _serve(self):
        server = await asyncio.start_server(self._client, host="0.0.0.0", port=PORT)
        log.info("voice satellite %r listening on port %d", self.friendly_name, PORT)
        # zeroconf's blocking API must not run on this event loop
        threading.Thread(target=self._advertise, name="mdns", daemon=True).start()
        self.ready.set()
        async with server:
            await server.serve_forever()

    def _advertise(self):
        try:
            from zeroconf import IPVersion, ServiceInfo, Zeroconf
            addrs = sorted({i[4][0] for i in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET)
                            if not i[4][0].startswith("127.")})
            info = ServiceInfo(
                "_esphomelib._tcp.local.", f"{self.name}._esphomelib._tcp.local.",
                addresses=[socket.inet_aton(a) for a in addrs], port=PORT,
                properties={"version": self.version, "mac": self.mac.replace(":", ""),
                            "platform": "HOST", "board": "ha-desktop", "network": "wifi",
                            "friendly_name": self.friendly_name},
                server=f"{self.name}.local.")
            self.zc = Zeroconf(ip_version=IPVersion.V4Only)
            self.zc.register_service(info)
            log.info("advertised on mDNS at %s", addrs)
        except Exception:
            log.exception("mDNS advertisement failed (Home Assistant can still be pointed at this PC's address)")

    def _write(self, msg):
        if not self.writer:
            return
        payload = msg.SerializeToString()
        self.writer.write(b"\x00" + _varint(len(payload)) + _varint(TYPE_OF[type(msg)]) + payload)

    async def _client(self, reader, writer):
        peer = writer.get_extra_info("peername")
        if self.writer is not None:  # newest Home Assistant connection wins
            try:
                self.writer.close()
            except Exception:
                pass
        self.writer, self.voice_subscribed = writer, False
        log.info("Home Assistant connected from %s", peer)
        try:
            while True:
                if (await reader.readexactly(1)) != b"\x00":
                    log.warning("encrypted or unknown frame from %s; closing", peer)
                    break
                length = await _read_varint(reader)
                mtype = await _read_varint(reader)
                data = await reader.readexactly(length) if length else b""
                cls = MESSAGE_TYPE_TO_PROTO.get(mtype)
                if cls is None:
                    continue
                msg = cls()
                msg.ParseFromString(data)
                if not self._handle(msg):
                    break
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        except Exception:
            log.exception("satellite connection error")
        finally:
            if self.writer is writer:
                self.writer, self.voice_subscribed = None, False
                if self.turn:
                    self.turn.error = "Home Assistant disconnected"
                    self.turn.accepted.set()
                    self.turn.done.set()
            try:
                writer.close()
            except Exception:
                pass
            log.info("Home Assistant disconnected")
            self.on_event("connection", {"connected": False})

    def _handle(self, msg):
        t = type(msg)
        if t is pb.HelloRequest:
            self._write(pb.HelloResponse(api_version_major=1, api_version_minor=10,
                                         server_info=f"HA Desktop {self.version}", name=self.name))
        elif t is pb.AuthenticationRequest:
            self._write(pb.AuthenticationResponse(invalid_password=False))
        elif t is pb.DisconnectRequest:
            self._write(pb.DisconnectResponse())
            return False
        elif t is pb.PingRequest:
            self._write(pb.PingResponse())
        elif t is pb.DeviceInfoRequest:
            self._write(pb.DeviceInfoResponse(
                uses_password=False, name=self.name, friendly_name=self.friendly_name,
                mac_address=self.mac, esphome_version="2025.10.0", model="HA Desktop",
                manufacturer="HA Desktop", project_name="ha-desktop.voice", project_version=self.version,
                voice_assistant_feature_flags=F_VOICE | F_API_AUDIO | F_TIMERS | F_ANNOUNCE | F_START_CONV))
        elif t is pb.ListEntitiesRequest:
            self._write(pb.ListEntitiesDoneResponse())
        elif t is pb.SubscribeVoiceAssistantRequest:
            self.voice_subscribed = bool(msg.subscribe)
            log.info("Home Assistant %s voice requests", "subscribed to" if msg.subscribe else "unsubscribed from")
            self.on_event("connection", {"connected": self.voice_subscribed})
        elif t is pb.VoiceAssistantConfigurationRequest:
            self._write(pb.VoiceAssistantConfigurationResponse(
                available_wake_words=[pb.VoiceAssistantWakeWord(id=k, wake_word=v, trained_languages=["en"])
                                      for k, v in self.wake_words.items()],
                active_wake_words=[self.active_wake_word], max_active_wake_words=1))
        elif t is pb.VoiceAssistantSetConfiguration:
            if msg.active_wake_words:
                self.active_wake_word = msg.active_wake_words[0]
                self.on_event("wake_word", {"id": self.active_wake_word})
        elif t is pb.VoiceAssistantResponse:
            if self.turn:
                self.turn.refused = bool(msg.error)
                self.turn.accepted.set()
        elif t is pb.VoiceAssistantEventResponse:
            self._pipeline_event(msg)
        elif t is pb.VoiceAssistantTimerEventResponse:
            self.on_event("timer", {"event": TIMER_EVENTS.get(msg.event_type, "updated"), "id": msg.timer_id,
                                    "name": msg.name, "total": msg.total_seconds, "left": msg.seconds_left,
                                    "active": msg.is_active, "at": time.monotonic()})
        elif t is pb.VoiceAssistantAnnounceRequest:
            self.on_event("announce", {"media": msg.media_id, "text": msg.text,
                                       "preannounce": msg.preannounce_media_id,
                                       "start_conversation": msg.start_conversation})
        # everything else (states, services, time, bluetooth…) isn't used by a voice satellite
        return True

    def _pipeline_event(self, msg):
        name = E.get(msg.event_type, str(msg.event_type))
        data = {d.name: d.value for d in msg.data}
        turn = self.turn
        if turn is None:
            return
        with turn.lock:
            turn.events.append((name, data))
        if name in ("stt_vad_end", "stt_end"):
            turn.stop_audio.set()
        if name == "stt_end":
            turn.heard = data.get("text", "")
        elif name == "intent_end":
            turn.conversation_id = data.get("conversation_id") or turn.conversation_id
            turn.continue_conversation = data.get("continue_conversation") == "1"
        elif name == "tts_end":
            turn.tts_url = data.get("url")
        elif name == "error":
            turn.error = data.get("message") or data.get("code") or "error"
            turn.stop_audio.set()
            turn.done.set()
        elif name == "run_end":
            turn.stop_audio.set()
            turn.done.set()
        self.on_event("pipeline", {"event": name, "data": data})
