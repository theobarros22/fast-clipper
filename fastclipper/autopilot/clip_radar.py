"""
Radar de Clipes da Comunidade (Twitch + Kick) por velocidade de visualizações (views/min).

Monitora canais autorizados em intervalos configuráveis (padrão: 60s) para detectar
clipes recém-criados pela própria audiência que estão ganhando tração rápido,
ranqueando por velocidade (`views_per_minute`) em vez de apenas total acumulado.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlencode
from urllib.request import Request, urlopen

logger = logging.getLogger(__name__)

_CHANNEL_RE = re.compile(r"^[a-zA-Z0-9_-]{2,40}$")
_USER_AGENT = "FastClipper-Radar/1.0 (+https://github.com/theobarros22/fast-clipper)"


def _parse_iso_ts(iso_str: Optional[str], fallback_ts: float) -> float:
    if not iso_str:
        return fallback_ts
    try:
        raw = str(iso_str).strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return fallback_ts


def compute_view_velocity(view_count: int, created_at_iso: Optional[str], now_ts: Optional[float] = None) -> tuple[float, float]:
    """Calcula `(age_minutes, views_per_minute)` com piso mínimo de 0.5 min para evitar explosão por divisão."""
    now = time.time() if now_ts is None else float(now_ts)
    created_ts = _parse_iso_ts(created_at_iso, now)
    age_min = max(0.5, (now - created_ts) / 60.0)
    views = max(0, int(view_count or 0))
    return round(age_min, 2), round(views / age_min, 2)


def _default_http_json(url: str, headers: Optional[Dict[str, str]] = None, timeout: float = 10.0) -> Any:
    hdrs = {"User-Agent": _USER_AGENT, "Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    req = Request(url, headers=hdrs, method="GET")
    with urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


@dataclass
class RadarChannel:
    platform: str  # "twitch" | "kick"
    channel: str
    authorization_ref: str
    enabled: bool = True

    def __post_init__(self) -> None:
        self.platform = str(self.platform or "").strip().lower()
        if self.platform not in ("twitch", "kick"):
            raise ValueError(f"Plataforma não suportada no radar: '{self.platform}' (use 'twitch' ou 'kick').")
        self.channel = str(self.channel or "").strip().lstrip("#@").lower()
        if not _CHANNEL_RE.fullmatch(self.channel):
            raise ValueError(f"Nome de canal inválido: '{self.channel}'.")
        self.authorization_ref = str(self.authorization_ref or "").strip()
        if not self.authorization_ref:
            raise ValueError(f"Canal '{self.channel}' exige authorization_ref explícita.")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "platform": self.platform,
            "channel": self.channel,
            "authorization_ref": self.authorization_ref,
            "enabled": self.enabled,
        }


@dataclass
class RadarClip:
    clip_id: str
    platform: str
    channel: str
    title: str
    url: str
    thumbnail_url: str
    creator_name: str
    view_count: int
    duration_s: float
    created_at: str
    age_minutes: float
    views_per_minute: float
    authorization_ref: str

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.clip_id}"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "key": self.key,
            "clip_id": self.clip_id,
            "platform": self.platform,
            "channel": self.channel,
            "title": self.title,
            "url": self.url,
            "thumbnail_url": self.thumbnail_url,
            "creator_name": self.creator_name,
            "view_count": self.view_count,
            "duration_s": self.duration_s,
            "created_at": self.created_at,
            "age_minutes": self.age_minutes,
            "views_per_minute": self.views_per_minute,
            "authorization_ref": self.authorization_ref,
        }


def fetch_kick_clips(
    channel: str,
    authorization_ref: str,
    http_get_json: Callable[[str, Optional[Dict[str, str]]], Any] = _default_http_json,
    now_ts: Optional[float] = None,
) -> List[RadarClip]:
    """Busca clipes recentes de um canal no Kick e calcula velocidade (views/min)."""
    url = f"https://kick.com/api/v2/channels/{channel}/clips?cursor=0&sort=date&time=day"
    data = http_get_json(url, None) or {}
    raw_clips = data.get("clips") if isinstance(data, dict) else []
    out: List[RadarClip] = []
    for item in raw_clips or []:
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        clip_url = str(item.get("clip_url") or item.get("video_url") or f"https://kick.com/{channel}?clip={cid}")
        created = str(item.get("created_at") or "")
        views = int(item.get("views") or item.get("view_count") or 0)
        age_m, vpm = compute_view_velocity(views, created, now_ts=now_ts)
        creator = item.get("creator")
        creator_name = str(creator.get("username") if isinstance(creator, dict) else (creator or ""))
        out.append(
            RadarClip(
                clip_id=cid,
                platform="kick",
                channel=channel,
                title=str(item.get("title") or f"Clipe {channel}"),
                url=clip_url,
                thumbnail_url=str(item.get("thumbnail_url") or ""),
                creator_name=creator_name,
                view_count=views,
                duration_s=float(item.get("duration") or 0.0),
                created_at=created,
                age_minutes=age_m,
                views_per_minute=vpm,
                authorization_ref=authorization_ref,
            )
        )
    return out


def fetch_twitch_clips(
    channel: str,
    authorization_ref: str,
    client_id: Optional[str] = None,
    access_token: Optional[str] = None,
    lookback_minutes: int = 120,
    http_get_json: Callable[[str, Optional[Dict[str, str]]], Any] = _default_http_json,
    now_ts: Optional[float] = None,
) -> List[RadarClip]:
    """Busca clipes recentes de um canal na Twitch via Helix API (ou retorna lista vazia se sem credenciais)."""
    cid = (client_id or os.environ.get("TWITCH_CLIENT_ID") or "").strip()
    token = (access_token or os.environ.get("TWITCH_ACCESS_TOKEN") or "").strip()
    if not cid or not token:
        raise RuntimeError(
            "Defina TWITCH_CLIENT_ID e TWITCH_ACCESS_TOKEN para consultar a API oficial de clipes da Twitch."
        )

    headers = {"Client-Id": cid, "Authorization": f"Bearer {token}"}
    user_url = f"https://api.twitch.tv/helix/users?{urlencode({'login': channel})}"
    user_data = http_get_json(user_url, headers) or {}
    users = user_data.get("data") or []
    if not users:
        return []
    broadcaster_id = str(users[0]["id"])

    now = time.time() if now_ts is None else float(now_ts)
    started_dt = datetime.fromtimestamp(now - max(5, lookback_minutes) * 60, tz=timezone.utc)
    started_iso = started_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    clips_url = (
        "https://api.twitch.tv/helix/clips?"
        + urlencode({"broadcaster_id": broadcaster_id, "started_at": started_iso, "first": 20})
    )
    clips_data = http_get_json(clips_url, headers) or {}
    out: List[RadarClip] = []
    for item in clips_data.get("data") or []:
        clip_id = str(item.get("id") or "").strip()
        if not clip_id:
            continue
        created = str(item.get("created_at") or "")
        views = int(item.get("view_count") or 0)
        age_m, vpm = compute_view_velocity(views, created, now_ts=now)
        out.append(
            RadarClip(
                clip_id=clip_id,
                platform="twitch",
                channel=channel,
                title=str(item.get("title") or f"Clipe {channel}"),
                url=str(item.get("url") or f"https://clips.twitch.tv/{clip_id}"),
                thumbnail_url=str(item.get("thumbnail_url") or ""),
                creator_name=str(item.get("creator_name") or ""),
                view_count=views,
                duration_s=float(item.get("duration") or 0.0),
                created_at=created,
                age_minutes=age_m,
                views_per_minute=vpm,
                authorization_ref=authorization_ref,
            )
        )
    return out


class ClipRadar:
    """Radar em background que consulta Twitch e Kick a cada N segundos e ranqueia clipes por views/min."""

    def __init__(
        self,
        poll_interval_s: float = 60.0,
        max_age_minutes: float = 60.0,
        min_views: int = 5,
        min_views_per_minute: float = 1.0,
        http_get_json: Callable[[str, Optional[Dict[str, str]]], Any] = _default_http_json,
        on_new_clip: Optional[Callable[[RadarClip], None]] = None,
    ):
        self._lock = threading.Lock()
        self.poll_interval_s = max(10.0, float(poll_interval_s))
        self.max_age_minutes = max(1.0, float(max_age_minutes))
        self.min_views = max(0, int(min_views))
        self.min_views_per_minute = max(0.0, float(min_views_per_minute))
        self._http_get_json = http_get_json
        self._on_new_clip = on_new_clip

        self._channels: List[RadarChannel] = []
        self._seen_keys: set[str] = set()
        self._clips_by_key: Dict[str, RadarClip] = {}
        self._running = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._last_scan_at: Optional[float] = None
        self._last_errors: List[str] = []

    def configure(
        self,
        channels: List[RadarChannel],
        poll_interval_s: Optional[float] = None,
        max_age_minutes: Optional[float] = None,
        min_views: Optional[int] = None,
        min_views_per_minute: Optional[float] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            self._channels = list(channels)
            if poll_interval_s is not None:
                self.poll_interval_s = max(10.0, float(poll_interval_s))
            if max_age_minutes is not None:
                self.max_age_minutes = max(1.0, float(max_age_minutes))
            if min_views is not None:
                self.min_views = max(0, int(min_views))
            if min_views_per_minute is not None:
                self.min_views_per_minute = max(0.0, float(min_views_per_minute))
        return self.status()

    def scan_once(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """Executa uma varredura imediata em todos os canais ativos e retorna novos clipes ranqueados."""
        now = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            channels = [c for c in self._channels if c.enabled]
            max_age = self.max_age_minutes
            min_v = self.min_views
            min_vpm = self.min_views_per_minute

        discovered: List[RadarClip] = []
        errors: List[str] = []

        for ch in channels:
            try:
                if ch.platform == "kick":
                    fetched = fetch_kick_clips(
                        channel=ch.channel,
                        authorization_ref=ch.authorization_ref,
                        http_get_json=self._http_get_json,
                        now_ts=now,
                    )
                else:
                    fetched = fetch_twitch_clips(
                        channel=ch.channel,
                        authorization_ref=ch.authorization_ref,
                        lookback_minutes=int(max_age) + 15,
                        http_get_json=self._http_get_json,
                        now_ts=now,
                    )
                discovered.extend(fetched)
            except Exception as exc:
                msg = f"{ch.platform}/{ch.channel}: {exc}"
                errors.append(msg)
                logger.warning("Radar falhou em %s", msg)

        # Filtra por idade e tração mínima e ordena por velocidade (views/min)
        qualified = [
            c
            for c in discovered
            if c.age_minutes <= max_age
            and c.view_count >= min_v
            and c.views_per_minute >= min_vpm
        ]
        qualified.sort(key=lambda c: (c.views_per_minute, c.view_count), reverse=True)

        new_clips: List[RadarClip] = []
        with self._lock:
            for clip in qualified:
                self._clips_by_key[clip.key] = clip
                if clip.key not in self._seen_keys:
                    self._seen_keys.add(clip.key)
                    new_clips.append(clip)
            self._last_scan_at = now
            self._last_errors = errors

        if self._on_new_clip:
            for clip in new_clips:
                try:
                    self._on_new_clip(clip)
                except Exception as exc:
                    logger.warning("Callback de novo clipe falhou para %s: %s", clip.key, exc)

        return {
            "scanned_channels": len(channels),
            "new_clips": [c.to_dict() for c in new_clips],
            "top_clips": self.top_clips(limit=30),
            "errors": errors,
            "scanned_at": now,
        }

    def top_clips(self, limit: int = 30) -> List[Dict[str, Any]]:
        with self._lock:
            ranked = sorted(
                self._clips_by_key.values(),
                key=lambda c: (c.views_per_minute, c.view_count),
                reverse=True,
            )
            return [c.to_dict() for c in ranked[: max(1, int(limit))]]

    def start(self) -> Dict[str, Any]:
        with self._lock:
            if self._running:
                return self.status()
            self._running = True
            self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="autopilot-clip-radar", daemon=True)
        self._thread.start()
        return self.status()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.scan_once()
            except Exception as exc:
                logger.warning("Erro no ciclo do ClipRadar: %s", exc)
            self._stop.wait(timeout=self.poll_interval_s)
        with self._lock:
            self._running = False

    def stop(self) -> Dict[str, Any]:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None
        with self._lock:
            self._running = False
        return self.status()

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "running": self._running,
                "poll_interval_s": self.poll_interval_s,
                "max_age_minutes": self.max_age_minutes,
                "min_views": self.min_views,
                "min_views_per_minute": self.min_views_per_minute,
                "channels": [c.to_dict() for c in self._channels],
                "total_seen": len(self._seen_keys),
                "last_scan_at": self._last_scan_at,
                "last_errors": list(self._last_errors),
                "top_clips": sorted(
                    (c.to_dict() for c in self._clips_by_key.values()),
                    key=lambda d: (d["views_per_minute"], d["view_count"]),
                    reverse=True,
                )[:30],
            }
