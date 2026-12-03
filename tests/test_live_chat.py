"""
Testes do leitor de chat de live (Twitch IRC anônimo + YouTube + recuo antes do pico).
"""

from __future__ import annotations

import socket
import threading
import time
from typing import List

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app, live_chat_monitor
from fastclipper.live.chat_reader import (
    LiveChatMonitor,
    extract_youtube_video_id,
    normalize_twitch_channel,
    parse_twitch_privmsg,
)


class MockTwitchIrcServer:
    """Servidor TCP IRC mínimo para testar NICK/JOIN/PING/PRIVMSG localmente sem rede."""

    def __init__(self):
        self._srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._srv.bind(("127.0.0.1", 0))
        self.port = self._srv.getsockname()[1]
        self._srv.listen(2)
        self._stop = threading.Event()
        self.received_lines: List[str] = []
        self.pong_received = threading.Event()
        self._conn = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        self._srv.settimeout(0.5)
        while not self._stop.is_set():
            try:
                conn, _ = self._srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            self._conn = conn
            conn.settimeout(0.5)
            buf = ""
            while not self._stop.is_set():
                try:
                    data = conn.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
                buf += data.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.strip("\r")
                    self.received_lines.append(line)
                    if line.startswith("JOIN #"):
                        conn.sendall(b"PING :tmi.twitch.tv\r\n")
                        conn.sendall(b":viewer1!viewer1@viewer1.tmi.twitch.tv PRIVMSG #coringa :CARACA QUE JOGADA!\r\n")
                        conn.sendall(b":viewer2!viewer2@viewer2.tmi.twitch.tv PRIVMSG #coringa :CLIPA ISSO!\r\n")
                    elif line.startswith("PONG"):
                        self.pong_received.set()

    def close(self) -> None:
        self._stop.set()
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
        try:
            self._srv.close()
        except Exception:
            pass


def test_parsers_twitch_e_youtube():
    assert normalize_twitch_channel("https://www.twitch.tv/Gaules") == "gaules"
    assert normalize_twitch_channel("#loud_coringa") == "loud_coringa"
    with pytest.raises(ValueError):
        normalize_twitch_channel("!")

    assert extract_youtube_video_id("https://www.youtube.com/watch?v=FN-3R4bpfEw") == "FN-3R4bpfEw"
    assert extract_youtube_video_id("https://youtu.be/FN-3R4bpfEw") == "FN-3R4bpfEw"
    assert extract_youtube_video_id("https://www.youtube.com/live/FN-3R4bpfEw") == "FN-3R4bpfEw"
    assert extract_youtube_video_id("FN-3R4bpfEw") == "FN-3R4bpfEw"

    parsed = parse_twitch_privmsg(":joao!joao@joao.tmi.twitch.tv PRIVMSG #gaules :MEU DEUS!!")
    assert parsed == ("joao", "MEU DEUS!!")
    assert parse_twitch_privmsg("PING :tmi.twitch.tv") is None


def test_detect_spikes_recua_clipe_antes_do_pico():
    mon = LiveChatMonitor(bucket_duration_s=3.0, zscore_threshold=2.0, pre_roll_s=6.0, clip_duration_s=25.0)
    # Baseline estável: 1 msg a cada 3s de t=0s a t=57s
    for sec in range(0, 60, 3):
        mon.add_message("user", "normal", timestamp_s=float(sec))
    # Explosão de chat em t=60..62s (25 mensagens em 2s)
    for i in range(25):
        mon.add_message(f"fan{i}", "CARACA!!", timestamp_s=60.0 + i * 0.08)
    # Volta ao normal depois
    for sec in range(66, 90, 3):
        mon.add_message("user", "normal", timestamp_s=float(sec))

    spikes = mon.detect_spikes()
    assert len(spikes) >= 1
    sp = spikes[0]
    assert 60.0 <= sp["spike_timestamp_s"] <= 63.0
    # Clipe deve começar exatamente pre_roll_s (6s) antes do pico
    assert sp["inicio_s"] == pytest.approx(sp["spike_timestamp_s"] - 6.0, abs=0.05)
    assert sp["fim_s"] == pytest.approx(sp["inicio_s"] + 25.0, abs=0.05)


def test_twitch_irc_anonimo_conecta_responde_ping_e_le_mensagens():
    srv = MockTwitchIrcServer()
    mon = LiveChatMonitor()
    try:
        st = mon.start_twitch("coringa", host="127.0.0.1", port=srv.port, use_tls=False)
        assert st["active"] is True
        assert st["platform"] == "twitch"
        assert st["target"] == "coringa"

        assert srv.pong_received.wait(timeout=3.0), "Cliente não respondeu PING com PONG"
        deadline = time.time() + 3.0
        while mon.status()["message_count"] < 2 and time.time() < deadline:
            time.sleep(0.05)

        st2 = mon.status()
        assert st2["message_count"] == 2
        texts = [m["message"] for m in st2["recent_messages"]]
        assert "CARACA QUE JOGADA!" in texts
        assert "CLIPA ISSO!" in texts
        assert any(ln.startswith("NICK justinfan") for ln in srv.received_lines)
        assert "JOIN #coringa" in srv.received_lines
    finally:
        mon.stop()
        srv.close()


def test_endpoints_api_live_chat():
    tc = TestClient(app)
    live_chat_monitor.stop()

    r0 = tc.get("/api/v1/live/chat/status")
    assert r0.status_code == 200
    assert r0.json()["active"] is False

    # Injeta mensagens para testar /spikes via HTTP
    for sec in range(0, 45, 3):
        live_chat_monitor.add_message("u", "ok", timestamp_s=float(sec))
    for i in range(20):
        live_chat_monitor.add_message(f"h{i}", "GOOOL", timestamp_s=48.0 + i * 0.1)

    r_sp = tc.get("/api/v1/live/chat/spikes?pre_roll_s=8&clip_duration_s=20")
    assert r_sp.status_code == 200
    body = r_sp.json()
    assert body["count"] >= 1
    assert body["spikes"][0]["pre_roll_s"] == 8.0
    assert body["spikes"][0]["fim_s"] - body["spikes"][0]["inicio_s"] == pytest.approx(20.0, abs=0.05)

    r_stop = tc.post("/api/v1/live/chat/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["active"] is False
