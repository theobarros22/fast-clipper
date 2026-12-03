"""
Leitor de chat de live (Twitch IRC anônimo em stdlib + YouTube via pytchat opcional)
alimentando o `ChatSpikeDetector` com recuo automático antes do pico.

Por que recuar o clipe alguns segundos antes do pico do chat?
Porque o chat reage com ~4 a 8 segundos de atraso em relação ao acontecimento na tela.
"""

from __future__ import annotations

import logging
import random
import re
import socket
import ssl
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from fastclipper.signals.chat_analyzer import ChatSpikeDetector

logger = logging.getLogger(__name__)

_PRIVMSG_RE = re.compile(r"^:([^!\s]+)![^\s]+\s+PRIVMSG\s+#[^\s]+\s+:(.*)$")
_CHANNEL_RE = re.compile(r"^[a-zA-Z0-9_]{2,30}$")


def normalize_twitch_channel(channel_or_url: str) -> str:
    """Extrai e normaliza o nome do canal Twitch a partir do nome ou URL."""
    raw = str(channel_or_url or "").strip()
    if not raw:
        raise ValueError("Informe o nome ou URL do canal da Twitch.")
    if "://" in raw or "twitch.tv/" in raw.lower():
        parsed = urlparse(raw if "://" in raw else f"https://{raw}")
        parts = [p for p in parsed.path.split("/") if p]
        raw = parts[0] if parts else ""
    channel = raw.lstrip("#@").strip().lower()
    if not _CHANNEL_RE.fullmatch(channel):
        raise ValueError(f"Nome de canal Twitch inválido: '{channel_or_url}'.")
    return channel


def extract_youtube_video_id(url_or_id: str) -> str:
    """Extrai o video_id (11 caracteres) de uma URL do YouTube ou aceita o ID direto."""
    raw = str(url_or_id or "").strip()
    if re.fullmatch(r"[a-zA-Z0-9_-]{11}", raw):
        return raw
    parsed = urlparse(raw if "://" in raw else f"https://{raw}")
    qs = parse_qs(parsed.query)
    if qs.get("v"):
        return qs["v"][0]
    parts = [p for p in parsed.path.split("/") if p]
    if parts:
        if parts[0] in ("live", "shorts", "embed") and len(parts) >= 2:
            return parts[1]
        if "youtu.be" in (parsed.netloc or "").lower():
            return parts[0]
    raise ValueError(f"Não foi possível extrair o ID do vídeo do YouTube: '{url_or_id}'.")


def parse_twitch_privmsg(line: str) -> Optional[Tuple[str, str]]:
    """Extrai `(usuario, mensagem)` de uma linha IRC `PRIVMSG` da Twitch."""
    clean = (line or "").strip("\r\n")
    m = _PRIVMSG_RE.match(clean)
    if not m:
        return None
    return m.group(1), m.group(2)


class LiveChatMonitor:
    """Monitor de chat em tempo real (Twitch IRC anônimo ou YouTube) integrado ao ChatSpikeDetector."""

    def __init__(
        self,
        bucket_duration_s: float = 3.0,
        zscore_threshold: float = 2.0,
        pre_roll_s: float = 6.0,
        clip_duration_s: float = 25.0,
        max_messages: int = 20000,
    ):
        self._lock = threading.Lock()
        self._messages: List[Dict[str, Any]] = []
        self._max_messages = max(100, int(max_messages))
        self.detector = ChatSpikeDetector(
            bucket_duration_s=bucket_duration_s,
            zscore_threshold=zscore_threshold,
        )
        self.pre_roll_s = max(0.0, float(pre_roll_s))
        self.clip_duration_s = max(3.0, float(clip_duration_s))

        self._active = False
        self._platform: Optional[str] = None
        self._target: Optional[str] = None
        self._started_at: float = 0.0
        self._last_error: Optional[str] = None
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._sock: Optional[socket.socket] = None

    def start_twitch(
        self,
        channel_or_url: str,
        host: str = "irc.chat.twitch.tv",
        port: int = 6697,
        use_tls: bool = True,
        timeout: float = 6.0,
    ) -> Dict[str, Any]:
        """Conecta ao chat da Twitch via IRC anônimo (`justinfan`, sem OAuth/token)."""
        channel = normalize_twitch_channel(channel_or_url)
        self.stop()

        raw_sock = socket.create_connection((host, int(port)), timeout=timeout)
        if use_tls:
            ctx = ssl.create_default_context()
            sock: socket.socket = ctx.wrap_socket(raw_sock, server_hostname=host)
        else:
            sock = raw_sock
        sock.settimeout(1.0)

        nick = f"justinfan{random.randint(10000, 99999)}"
        try:
            sock.sendall(f"NICK {nick}\r\nJOIN #{channel}\r\n".encode("utf-8"))
        except Exception as exc:
            sock.close()
            self._last_error = str(exc)
            raise

        with self._lock:
            self._messages = []
            self._sock = sock
            self._active = True
            self._platform = "twitch"
            self._target = channel
            self._started_at = time.time()
            self._last_error = None
            self._stop.clear()

        self._thread = threading.Thread(
            target=self._twitch_loop,
            args=(sock,),
            name=f"twitch-chat-{channel}",
            daemon=True,
        )
        self._thread.start()
        logger.info("Monitor de chat Twitch conectado em #%s (%s:%d)", channel, host, port)
        return self.status()

    def start_youtube(self, url_or_id: str) -> Dict[str, Any]:
        """Conecta ao chat ao vivo do YouTube usando `pytchat` (opcional)."""
        video_id = extract_youtube_video_id(url_or_id)
        try:
            import pytchat  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Biblioteca opcional 'pytchat' não está instalada. Instale com: pip install pytchat"
            ) from exc

        self.stop()
        chat = pytchat.create(video_id=video_id)
        with self._lock:
            self._messages = []
            self._active = True
            self._platform = "youtube"
            self._target = video_id
            self._started_at = time.time()
            self._last_error = None
            self._stop.clear()

        self._thread = threading.Thread(
            target=self._youtube_loop,
            args=(chat,),
            name=f"yt-chat-{video_id}",
            daemon=True,
        )
        self._thread.start()
        logger.info("Monitor de chat YouTube iniciado para vídeo %s", video_id)
        return self.status()

    def _twitch_loop(self, sock: socket.socket) -> None:
        buf = ""
        try:
            while not self._stop.is_set():
                try:
                    chunk = sock.recv(4096)
                except socket.timeout:
                    continue
                if not chunk:
                    break
                buf += chunk.decode("utf-8", errors="replace")
                while "\n" in buf:
                    line, buf = buf.split("\n", 1)
                    line = line.rstrip("\r")
                    if line.startswith("PING"):
                        reply = line.replace("PING", "PONG", 1) + "\r\n"
                        try:
                            sock.sendall(reply.encode("utf-8"))
                        except Exception:
                            break
                        continue
                    parsed = parse_twitch_privmsg(line)
                    if parsed:
                        user, text = parsed
                        self.add_message(user=user, message=text)
        except Exception as exc:
            if not self._stop.is_set():
                self._last_error = str(exc)
                logger.warning("Leitor de chat Twitch encerrado: %s", exc)
        finally:
            with self._lock:
                self._active = False
                if self._sock is sock:
                    self._sock = None
            try:
                sock.close()
            except Exception:
                pass

    def _youtube_loop(self, chat: Any) -> None:
        try:
            while not self._stop.is_set() and chat.is_alive():
                for c in chat.get().sync_items():
                    self.add_message(user=str(c.author.name), message=str(c.message))
                time.sleep(0.5)
        except Exception as exc:
            if not self._stop.is_set():
                self._last_error = str(exc)
                logger.warning("Leitor de chat YouTube encerrado: %s", exc)
        finally:
            try:
                chat.terminate()
            except Exception:
                pass
            with self._lock:
                self._active = False

    def add_message(self, user: str, message: str, timestamp_s: Optional[float] = None) -> None:
        """Registra uma mensagem no buffer com timestamp relativo ao início do monitoramento."""
        with self._lock:
            if self._started_at <= 0.0:
                self._started_at = time.time()
            rel_s = float(time.time() - self._started_at) if timestamp_s is None else float(timestamp_s)
            self._messages.append(
                {
                    "timestamp_s": round(max(0.0, rel_s), 3),
                    "user": str(user),
                    "message": str(message),
                }
            )
            if len(self._messages) > self._max_messages:
                self._messages = self._messages[-self._max_messages :]

    def detect_spikes(
        self,
        pre_roll_s: Optional[float] = None,
        clip_duration_s: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Executa o ChatSpikeDetector e devolve janelas de clipe recuadas antes de cada pico."""
        lead = self.pre_roll_s if pre_roll_s is None else max(0.0, float(pre_roll_s))
        dur = self.clip_duration_s if clip_duration_s is None else max(3.0, float(clip_duration_s))

        with self._lock:
            msgs = list(self._messages)

        spikes = self.detector.analyze_chat(msgs)
        out: List[Dict[str, Any]] = []
        for ev in spikes:
            # Recua o início do clipe `lead` segundos antes do pico do chat para capturar a causa na tela
            inicio_s = round(max(0.0, float(ev.timestamp_s) - lead), 2)
            fim_s = round(inicio_s + dur, 2)
            out.append(
                {
                    "spike_timestamp_s": ev.timestamp_s,
                    "inicio_s": inicio_s,
                    "fim_s": fim_s,
                    "pre_roll_s": lead,
                    "intensity": ev.intensity,
                    "label": ev.label,
                    "metadata": ev.metadata,
                }
            )
        return out

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        with self._lock:
            sock = self._sock
            self._sock = None
            self._active = False
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "active": self._active,
                "platform": self._platform,
                "target": self._target,
                "message_count": len(self._messages),
                "pre_roll_s": self.pre_roll_s,
                "zscore_threshold": self.detector.zscore_threshold,
                "recent_messages": list(self._messages[-15:]),
                "last_error": self._last_error,
            }
