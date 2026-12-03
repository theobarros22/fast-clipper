"""
Testes da integração OBS WebSocket v5 (handshake RFC 6455, autenticação SHA-256,
eventos de troca de cena, conversão em segmentos 9:16 e endpoints FastAPI).
"""

from __future__ import annotations

import base64
import hashlib
import json
import socket
import struct
import threading
import time
from typing import List, Optional

from fastapi.testclient import TestClient

from fastclipper.api.app import app, obs_client
from fastclipper.ingest.obs_websocket import (
    ObsSceneTimeline,
    ObsWebSocketClient,
    compute_obs_v5_auth,
)
from fastclipper.layouts.config import LayoutMode

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class MockObsV5Server:
    """Servidor TCP/WebSocket mínimo que fala o protocolo OBS WebSocket v5 real."""

    def __init__(self, password: str = "segredo123"):
        self.password = password
        self.salt = "salt_teste_obs"
        self.challenge = "challenge_teste_obs"
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(2)
        self._stop = threading.Event()
        self._conn: Optional[socket.socket] = None
        self._lock = threading.Lock()
        self.auth_ok = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _send_text(self, conn: socket.socket, payload: dict) -> None:
        raw = json.dumps(payload).encode("utf-8")
        length = len(raw)
        if length < 126:
            hdr = bytes([0x81, length])
        else:
            hdr = bytes([0x81, 126]) + struct.pack("!H", length)
        conn.sendall(hdr + raw)

    def _recv_client_text(self, conn: socket.socket) -> str:
        hdr = conn.recv(2)
        length = hdr[1] & 0x7F
        if length == 126:
            length = struct.unpack("!H", conn.recv(2))[0]
        mask = conn.recv(4)
        data = b""
        while len(data) < length:
            data += conn.recv(length - len(data))
        unmasked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return unmasked.decode("utf-8")

    def _serve(self) -> None:
        self._srv.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                req = conn.recv(4096).decode("latin-1")
                key = ""
                for line in req.splitlines():
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")
                conn.sendall(
                    (
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii")
                )
                # op 0: Hello
                self._send_text(
                    conn,
                    {
                        "op": 0,
                        "d": {
                            "obsWebSocketVersion": "5.4.2",
                            "rpcVersion": 1,
                            "authentication": {"challenge": self.challenge, "salt": self.salt},
                        },
                    },
                )
                # op 1: Identify
                ident = json.loads(self._recv_client_text(conn))
                expected = compute_obs_v5_auth(self.password, self.salt, self.challenge)
                if ident.get("op") == 1 and (ident.get("d") or {}).get("authentication") == expected:
                    self.auth_ok = True
                    self._send_text(conn, {"op": 2, "d": {"negotiatedRpcVersion": 1}})
                    with self._lock:
                        self._conn = conn
                    while not self._stop.is_set():
                        time.sleep(0.05)
                else:
                    conn.sendall(bytes([0x88, 0x00]))
                    conn.close()
            except Exception:
                try:
                    conn.close()
                except Exception:
                    pass

    def emit_scene_change(self, scene_name: str) -> None:
        with self._lock:
            assert self._conn is not None
            self._send_text(
                self._conn,
                {
                    "op": 5,
                    "d": {
                        "eventType": "CurrentProgramSceneChanged",
                        "eventIntent": 4,
                        "eventData": {"sceneName": scene_name},
                    },
                },
            )

    def close(self) -> None:
        self._stop.set()
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
        try:
            self._srv.close()
        except Exception:
            pass


def test_obs_timeline_gera_segmentos_exatos_e_funde_iguais():
    tl = ObsSceneTimeline(scene_layout_map={"GTA VI": "stacked", "Camera Cheia": "solo"})
    tl.record_scene("GTA VI", timestamp_s=100.0)
    tl.record_scene("GTA VI - Menu", timestamp_s=103.0)  # ainda stacked -> funde
    tl.record_scene("Camera Cheia", timestamp_s=105.25)
    tl.record_scene("GTA VI", timestamp_s=108.5)

    segs = tl.to_layout_segments(clip_start_s=102.0, clip_end_s=112.0)
    assert [s.mode for s in segs] == [LayoutMode.STACKED, LayoutMode.SOLO, LayoutMode.STACKED]
    assert segs[0].start_s == 0.0 and segs[0].end_s == 3.25
    assert segs[1].start_s == 3.25 and segs[1].end_s == 6.5
    assert segs[2].start_s == 6.5 and segs[2].end_s == 10.0

    # Heuristicas padrao de Just Chatting funcionam sem mapeamento explicito
    tl_auto = ObsSceneTimeline()
    assert tl_auto.resolve_mode("Just Chatting") == LayoutMode.SOLO
    assert tl_auto.resolve_mode("Gameplay Ranked") == LayoutMode.STACKED


def test_obs_websocket_v5_autenticacao_e_eventos_reais():
    srv = MockObsV5Server(password="minha_senha_obs")
    received: List[str] = []
    client = ObsWebSocketClient(on_scene_change=lambda ev: received.append(ev.scene_name))
    try:
        st = client.connect(
            host="127.0.0.1",
            port=srv.port,
            password="minha_senha_obs",
            scene_layout_map={"Gameplay": "stacked", "Just Chatting": "solo"},
        )
        assert st["connected"] is True
        assert st["obs_websocket_version"] == "5.4.2"
        assert srv.auth_ok is True

        srv.emit_scene_change("Gameplay")
        srv.emit_scene_change("Just Chatting")
        deadline = time.time() + 3.0
        while len(received) < 2 and time.time() < deadline:
            time.sleep(0.05)

        assert received == ["Gameplay", "Just Chatting"]
        st2 = client.status()
        assert st2["current_scene"]["scene_name"] == "Just Chatting"
        assert st2["current_scene"]["mode"] == "solo"
    finally:
        client.disconnect()
        srv.close()


def test_endpoints_api_obs():
    srv = MockObsV5Server(password="api_pass")
    tc = TestClient(app)
    try:
        r0 = tc.get("/api/v1/obs/status")
        assert r0.status_code == 200
        assert r0.json()["connected"] is False

        r1 = tc.post(
            "/api/v1/obs/connect",
            json={
                "host": "127.0.0.1",
                "port": srv.port,
                "password": "api_pass",
                "scene_layout_map": {"Gameplay": "stacked", "Conversa": "solo"},
            },
        )
        assert r1.status_code == 200, r1.text
        assert r1.json()["connected"] is True

        r2 = tc.post("/api/v1/obs/scene-map", json={"scene_layout_map": {"GTA": "stacked", "IRL": "solo"}})
        assert r2.status_code == 200
        assert r2.json()["scene_layout_map"]["irl"] == "solo"

        r3 = tc.post("/api/v1/obs/disconnect")
        assert r3.status_code == 200
        assert r3.json()["connected"] is False
    finally:
        obs_client.disconnect()
        srv.close()
