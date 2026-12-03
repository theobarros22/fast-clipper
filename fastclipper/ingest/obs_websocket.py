"""
Cliente nativo OBS WebSocket v5 (OBS Studio 28+) e linha do tempo de cenas.

Implementação 100% em biblioteca padrão do Python (RFC 6455 + autenticação SHA-256
do protocolo OBS WebSocket v5), sem dependências externas.

Permite:
- Ouvir trocas de cena em tempo real (`CurrentProgramSceneChanged`) com timestamp exato,
  eliminando falsos cortes em stingers/crossfades do OBS.
- Mapear nomes de cena do OBS para modos 9:16 do Fast Clipper (`stacked` vs `solo`).
- Converter o histórico de cenas em `List[SceneLayoutSegment]` pronto para o
  `LayoutEngine.build_segmented_filter_graph`.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import struct
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from fastclipper.layouts.config import LayoutMode
from fastclipper.layouts.scene_detector import SceneLayoutSegment

logger = logging.getLogger(__name__)

# Bitmask de inscrições de eventos do OBS WebSocket v5:
# General (1) | Scenes (4) | Outputs (64)
OBS_EVENT_SUBSCRIPTIONS = 1 | 4 | 64

DEFAULT_SOLO_HINTS = ("just chatting", "conversa", "full cam", "cam cheia", "camera cheia", "bate-papo", "intro", "encerramento")


def compute_obs_v5_auth(password: str, salt: str, challenge: str) -> str:
    """Calcula o hash de autenticação do OBS WebSocket v5: base64(sha256(base64(sha256(pwd + salt)) + challenge))."""
    secret_hash = hashlib.sha256((password + salt).encode("utf-8")).digest()
    secret_b64 = base64.b64encode(secret_hash).decode("ascii")
    auth_hash = hashlib.sha256((secret_b64 + challenge).encode("utf-8")).digest()
    return base64.b64encode(auth_hash).decode("ascii")


@dataclass
class ObsSceneEvent:
    timestamp_s: float
    scene_name: str
    mode: LayoutMode

    def to_dict(self) -> Dict[str, Any]:
        return {
            "timestamp_s": round(float(self.timestamp_s), 6),
            "scene_name": self.scene_name,
            "mode": self.mode.value,
        }


class ObsSceneTimeline:
    """Armazena trocas de cena do OBS e gera segmentos de layout 9:16 para qualquer janela de clipe."""

    def __init__(
        self,
        scene_layout_map: Optional[Dict[str, str]] = None,
        default_mode: LayoutMode = LayoutMode.STACKED,
        max_events: int = 2000,
    ):
        self._lock = threading.Lock()
        self._events: List[ObsSceneEvent] = []
        self._scene_map: Dict[str, LayoutMode] = {}
        self._default_mode = default_mode
        self._max_events = max(50, int(max_events))
        if scene_layout_map:
            self.set_scene_map(scene_layout_map)

    def set_scene_map(self, mapping: Dict[str, str]) -> Dict[str, str]:
        parsed: Dict[str, LayoutMode] = {}
        for k, v in (mapping or {}).items():
            key = str(k or "").strip()
            if not key:
                continue
            val = str(v or "stacked").strip().lower()
            parsed[key.lower()] = LayoutMode.SOLO if val == "solo" else LayoutMode.STACKED
        with self._lock:
            self._scene_map = parsed
        return self.get_scene_map()

    def get_scene_map(self) -> Dict[str, str]:
        with self._lock:
            return {k: v.value for k, v in self._scene_map.items()}

    def resolve_mode(self, scene_name: str) -> LayoutMode:
        norm = str(scene_name or "").strip().lower()
        with self._lock:
            if norm in self._scene_map:
                return self._scene_map[norm]
            for pattern, mode in self._scene_map.items():
                if pattern and pattern in norm:
                    return mode
        if any(hint in norm for hint in DEFAULT_SOLO_HINTS):
            return LayoutMode.SOLO
        return self._default_mode

    def record_scene(self, scene_name: str, timestamp_s: Optional[float] = None) -> ObsSceneEvent:
        ts = float(time.time() if timestamp_s is None else timestamp_s)
        mode = self.resolve_mode(scene_name)
        ev = ObsSceneEvent(timestamp_s=ts, scene_name=str(scene_name), mode=mode)
        with self._lock:
            self._events.append(ev)
            if len(self._events) > self._max_events:
                self._events = self._events[-self._max_events :]
        return ev

    def list_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock:
            return [e.to_dict() for e in self._events[-max(1, int(limit)) :]]

    def current_scene(self) -> Optional[ObsSceneEvent]:
        with self._lock:
            return self._events[-1] if self._events else None

    def to_layout_segments(
        self,
        clip_start_s: float,
        clip_end_s: float,
        min_segment_s: float = 0.2,
    ) -> List[SceneLayoutSegment]:
        """Converte o histórico de cenas do OBS em segmentos relativos [0.0 .. dur] para o clipe."""
        start_s = float(clip_start_s)
        end_s = float(clip_end_s)
        dur = max(0.05, end_s - start_s)

        with self._lock:
            events = sorted(self._events, key=lambda e: e.timestamp_s)

        if not events:
            return []

        # Cena ativa no início do clipe (último evento <= start_s)
        active: Optional[ObsSceneEvent] = None
        in_window: List[ObsSceneEvent] = []
        for ev in events:
            if ev.timestamp_s <= start_s:
                active = ev
            elif ev.timestamp_s < end_s:
                in_window.append(ev)
            else:
                break

        initial_mode = active.mode if active is not None else self._default_mode
        initial_name = active.scene_name if active is not None else "padrão"

        raw: List[SceneLayoutSegment] = []
        cur_t = 0.0
        cur_mode = initial_mode
        cur_name = initial_name

        for ev in in_window:
            rel = ev.timestamp_s - start_s
            if rel - cur_t < min_segment_s:
                cur_mode = ev.mode
                cur_name = ev.scene_name
                continue
            raw.append(
                SceneLayoutSegment(
                    start_s=cur_t,
                    end_s=rel,
                    mode=cur_mode,
                    focus_center_x_ratio=0.5 if cur_mode == LayoutMode.SOLO else None,
                    reason=f"OBS cena: {cur_name}",
                )
            )
            cur_t = rel
            cur_mode = ev.mode
            cur_name = ev.scene_name

        if dur - cur_t > 0.0:
            raw.append(
                SceneLayoutSegment(
                    start_s=cur_t,
                    end_s=dur,
                    mode=cur_mode,
                    focus_center_x_ratio=0.5 if cur_mode == LayoutMode.SOLO else None,
                    reason=f"OBS cena: {cur_name}",
                )
            )

        # Funde segmentos vizinhos com o mesmo modo (ex.: duas cenas diferentes de Gameplay -> ambos STACKED)
        merged: List[SceneLayoutSegment] = []
        for seg in raw:
            if merged and merged[-1].mode == seg.mode:
                merged[-1].end_s = seg.end_s
            else:
                merged.append(seg)
        return merged


class _SimpleWebSocket:
    """Cliente WebSocket RFC 6455 mínimo em stdlib (texto + ping/pong + close)."""

    def __init__(self, host: str, port: int, timeout: float = 5.0):
        self._sock = socket.create_connection((host, int(port)), timeout=timeout)
        self._sock.settimeout(timeout)
        self._handshake(host, int(port))
        self._sock.settimeout(1.0)

    def _handshake(self, host: str, port: int) -> None:
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = (
            f"GET / HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self._sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError("Conexão encerrada durante handshake WebSocket.")
            buf += chunk
            if len(buf) > 16384:
                raise ConnectionError("Cabeçalho HTTP WebSocket muito grande.")
        header = buf.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        if " 101 " not in header.splitlines()[0]:
            raise ConnectionError(f"Handshake WebSocket recusado: {header.splitlines()[0]}")
        self._leftover = buf.split(b"\r\n\r\n", 1)[1]

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        if self._leftover:
            take = min(n, len(self._leftover))
            out.extend(self._leftover[:take])
            self._leftover = self._leftover[take:]
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("Conexão WebSocket fechada pelo servidor.")
            out.extend(chunk)
        return bytes(out)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def recv_text(self) -> Optional[str]:
        """Lê o próximo frame de texto. Retorna None em timeout de leitura."""
        while True:
            try:
                hdr = self._recv_exact(2)
            except socket.timeout:
                return None
            opcode = hdr[0] & 0x0F
            masked = bool(hdr[1] & 0x80)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask_key = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length) if length > 0 else b""
            if masked:
                data = bytes(b ^ mask_key[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                raise ConnectionError("Servidor OBS encerrou a conexão WebSocket.")
            if opcode == 0x9:  # Ping -> responde Pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode == 0x1:  # Text
                return data.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._send_frame(0x8, b"")
        except Exception:
            pass
        try:
            self._sock.close()
        except Exception:
            pass


class ObsWebSocketClient:
    """Gerencia a conexão persistente com o OBS Studio via WebSocket v5 em background."""

    def __init__(
        self,
        timeline: Optional[ObsSceneTimeline] = None,
        on_scene_change: Optional[Callable[[ObsSceneEvent], None]] = None,
    ):
        self.timeline = timeline or ObsSceneTimeline()
        self._on_scene_change = on_scene_change
        self._lock = threading.Lock()
        self._ws: Optional[_SimpleWebSocket] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._connected = False
        self._host = "127.0.0.1"
        self._port = 4455
        self._obs_version: Optional[str] = None
        self._last_error: Optional[str] = None
        self._streaming: Optional[bool] = None
        self._recording: Optional[bool] = None

    def connect(
        self,
        host: str = "127.0.0.1",
        port: int = 4455,
        password: str = "",
        timeout: float = 5.0,
        scene_layout_map: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """Conecta ao OBS WebSocket v5, autentica e inicia o listener de eventos de cena."""
        self.disconnect()
        if scene_layout_map is not None:
            self.timeline.set_scene_map(scene_layout_map)

        self._host = str(host or "127.0.0.1").strip()
        self._port = int(port)
        self._stop.clear()
        self._last_error = None

        ws = _SimpleWebSocket(self._host, self._port, timeout=timeout)
        try:
            hello_raw = self._wait_message(ws, timeout=timeout)
            hello = json.loads(hello_raw)
            if hello.get("op") != 0:
                raise ConnectionError(f"Resposta inesperada do OBS (esperado op=0 Hello): {hello}")

            d = hello.get("d") or {}
            obs_ver = str(d.get("obsWebSocketVersion") or "")
            identify_d: Dict[str, Any] = {
                "rpcVersion": int(d.get("rpcVersion") or 1),
                "eventSubscriptions": OBS_EVENT_SUBSCRIPTIONS,
            }
            auth_info = d.get("authentication")
            if isinstance(auth_info, dict) and auth_info.get("challenge") and auth_info.get("salt"):
                identify_d["authentication"] = compute_obs_v5_auth(
                    password=password or "",
                    salt=str(auth_info["salt"]),
                    challenge=str(auth_info["challenge"]),
                )

            ws.send_text(json.dumps({"op": 1, "d": identify_d}))
            ident_raw = self._wait_message(ws, timeout=timeout)
            ident = json.loads(ident_raw)
            if ident.get("op") != 2:
                raise ConnectionError(f"Autenticação OBS WebSocket recusada: {ident}")

            with self._lock:
                self._ws = ws
                self._connected = True
                self._obs_version = obs_ver
        except Exception as exc:
            ws.close()
            self._last_error = str(exc)
            raise

        self._thread = threading.Thread(target=self._listen_loop, name="obs-ws-listener", daemon=True)
        self._thread.start()
        logger.info("Conectado ao OBS WebSocket v5 (%s:%d, v%s)", self._host, self._port, self._obs_version)
        return self.status()

    @staticmethod
    def _wait_message(ws: _SimpleWebSocket, timeout: float) -> str:
        deadline = time.time() + max(0.5, timeout)
        while time.time() < deadline:
            msg = ws.recv_text()
            if msg is not None:
                return msg
        raise TimeoutError("Tempo esgotado aguardando resposta do OBS WebSocket.")

    def _listen_loop(self) -> None:
        while not self._stop.is_set():
            with self._lock:
                ws = self._ws
            if ws is None:
                break
            try:
                raw = ws.recv_text()
            except Exception as exc:
                if not self._stop.is_set():
                    self._last_error = str(exc)
                    logger.warning("Conexão OBS WebSocket encerrada: %s", exc)
                break
            if raw is None:
                continue
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if msg.get("op") == 5:
                self._handle_event(msg.get("d") or {})

        with self._lock:
            self._connected = False
            if self._ws is not None:
                self._ws.close()
                self._ws = None

    def _handle_event(self, data: Dict[str, Any]) -> None:
        etype = str(data.get("eventType") or "")
        edata = data.get("eventData") or {}
        if etype == "CurrentProgramSceneChanged":
            scene = str(edata.get("sceneName") or "").strip()
            if scene:
                ev = self.timeline.record_scene(scene)
                logger.info("OBS trocou para cena '%s' -> modo %s", ev.scene_name, ev.mode.value)
                if self._on_scene_change:
                    try:
                        self._on_scene_change(ev)
                    except Exception:
                        pass
        elif etype == "StreamStateChanged":
            self._streaming = bool(edata.get("outputActive"))
        elif etype == "RecordStateChanged":
            self._recording = bool(edata.get("outputActive"))

    def disconnect(self) -> None:
        self._stop.set()
        with self._lock:
            ws = self._ws
            self._ws = None
            self._connected = False
        if ws is not None:
            ws.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def status(self) -> Dict[str, Any]:
        cur = self.timeline.current_scene()
        with self._lock:
            return {
                "connected": self._connected,
                "host": self._host,
                "port": self._port,
                "obs_websocket_version": self._obs_version,
                "current_scene": cur.to_dict() if cur else None,
                "streaming": self._streaming,
                "recording": self._recording,
                "scene_layout_map": self.timeline.get_scene_map(),
                "recent_events": self.timeline.list_events(20),
                "last_error": self._last_error,
            }
