"""
Testes do Radar de Clipes da Comunidade (Twitch + Kick, velocidade views/min e endpoints).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app
from fastclipper.autopilot.clip_radar import (
    ClipRadar,
    RadarChannel,
    compute_view_velocity,
)
from fastclipper.autopilot.routes import clip_radar


def _iso_ago(now_ts: float, minutes: float) -> str:
    dt = datetime.fromtimestamp(now_ts - minutes * 60.0, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_velocidade_ranqueia_clipe_recente_rapido_acima_de_clipe_antigo():
    now = 1_760_000_000.0
    # Clipe A: 2 min atrás, 40 views -> 20 views/min
    age_a, vpm_a = compute_view_velocity(40, _iso_ago(now, 2.0), now_ts=now)
    # Clipe B: 50 min atrás, 100 views -> 2 views/min
    age_b, vpm_b = compute_view_velocity(100, _iso_ago(now, 50.0), now_ts=now)

    assert age_a == 2.0 and vpm_a == 20.0
    assert age_b == 50.0 and vpm_b == 2.0
    assert vpm_a > vpm_b


def test_radar_exige_authorization_ref_e_valida_plataforma():
    with pytest.raises(ValueError, match="authorization_ref"):
        RadarChannel(platform="kick", channel="coringa", authorization_ref="")
    with pytest.raises(ValueError, match="Plataforma"):
        RadarChannel(platform="vimeo", channel="coringa", authorization_ref="ok")


def test_radar_kick_e_twitch_deduplica_e_ordena_por_velocidade(monkeypatch):
    now = 1_760_000_000.0
    monkeypatch.setenv("TWITCH_CLIENT_ID", "cid_teste")
    monkeypatch.setenv("TWITCH_ACCESS_TOKEN", "tok_teste")

    def _fake_http(url: str, headers: Optional[Dict[str, str]] = None) -> Any:
        if "kick.com/api/v2/channels/coringa/clips" in url:
            return {
                "clips": [
                    {
                        "id": "k_viral",
                        "title": "Fuga insana no GTA VI",
                        "clip_url": "https://kick.com/coringa?clip=k_viral",
                        "views": 60,
                        "duration": 28,
                        "created_at": _iso_ago(now, 2.0),  # 30 views/min
                        "creator": {"username": "viewer_br"},
                    },
                    {
                        "id": "k_velho",
                        "title": "Clipe velho fora da janela",
                        "views": 500,
                        "duration": 20,
                        "created_at": _iso_ago(now, 120.0),  # > 60 min -> filtrado
                    },
                ]
            }
        if "api.twitch.tv/helix/users" in url:
            return {"data": [{"id": "999"}]}
        if "api.twitch.tv/helix/clips" in url:
            return {
                "data": [
                    {
                        "id": "tw_1",
                        "title": "Clutch absurdo",
                        "url": "https://clips.twitch.tv/tw_1",
                        "view_count": 80,
                        "duration": 25.0,
                        "created_at": _iso_ago(now, 10.0),  # 8 views/min
                        "creator_name": "fan1",
                    }
                ]
            }
        raise AssertionError(f"URL inesperada: {url}")

    seen_callbacks: List[str] = []
    radar = ClipRadar(
        poll_interval_s=60.0,
        max_age_minutes=60.0,
        min_views=5,
        min_views_per_minute=2.0,
        http_get_json=_fake_http,
        on_new_clip=lambda c: seen_callbacks.append(c.key),
    )
    radar.configure(
        [
            RadarChannel(platform="kick", channel="coringa", authorization_ref="auth_1"),
            RadarChannel(platform="twitch", channel="gaules", authorization_ref="auth_2"),
        ]
    )

    # 1a varredura: acha os 2 clipes dentro da janela e ordena Kick (30 v/m) acima de Twitch (8 v/m)
    res1 = radar.scan_once(now_ts=now)
    assert res1["scanned_channels"] == 2
    assert res1["errors"] == []
    assert [c["key"] for c in res1["new_clips"]] == ["kick:k_viral", "twitch:tw_1"]
    assert res1["top_clips"][0]["views_per_minute"] == 30.0
    assert seen_callbacks == ["kick:k_viral", "twitch:tw_1"]

    # 2a varredura: mesmos clipes não disparam como novos novamente
    res2 = radar.scan_once(now_ts=now + 60.0)
    assert res2["new_clips"] == []
    assert len(res2["top_clips"]) == 2


def test_endpoints_api_autopilot_radar(monkeypatch):
    tc = TestClient(app)
    clip_radar.stop()

    now = 1_760_000_000.0
    monkeypatch.setattr(
        clip_radar,
        "_http_get_json",
        lambda url, hdrs=None: {
            "clips": [
                {
                    "id": "k_api_1",
                    "title": "Jogada ao vivo",
                    "views": 30,
                    "duration": 18,
                    "created_at": _iso_ago(now, 1.5),
                }
            ]
        },
    )

    r_cfg = tc.post(
        "/api/v1/autopilot/radar/config",
        json={
            "channels": [{"platform": "kick", "channel": "coringa", "authorization_ref": "ok"}],
            "poll_interval_s": 60,
            "max_age_minutes": 60,
            "min_views": 5,
            "min_views_per_minute": 1.0,
        },
    )
    assert r_cfg.status_code == 200, r_cfg.text
    assert len(r_cfg.json()["channels"]) == 1

    r_st = tc.get("/api/v1/autopilot/radar/status")
    assert r_st.status_code == 200
    assert r_st.json()["poll_interval_s"] == 60.0

    r_stop = tc.post("/api/v1/autopilot/radar/stop")
    assert r_stop.status_code == 200
    assert r_stop.json()["running"] is False
