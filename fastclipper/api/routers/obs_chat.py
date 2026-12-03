"""Rotas de OBS WebSocket v5 e Leitor de Chat ao Vivo (Twitch IRC + YouTube)."""

from __future__ import annotations

from typing import Dict, Literal, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field

from fastclipper.api.routers import get_app_module

router = APIRouter()


class ObsConnectRequest(BaseModel):
    host: str = "127.0.0.1"
    port: int = Field(4455, ge=1, le=65535)
    password: str = ""
    scene_layout_map: Optional[Dict[str, str]] = None


class ObsSceneMapRequest(BaseModel):
    scene_layout_map: Dict[str, str]


class LiveChatStartRequest(BaseModel):
    platform: Literal["twitch", "youtube"] = "twitch"
    channel_or_url: str
    pre_roll_s: float = Field(6.0, ge=0.0, le=60.0)
    clip_duration_s: float = Field(25.0, ge=3.0, le=180.0)
    zscore_threshold: float = Field(2.0, ge=1.0, le=10.0)


@router.get("/api/v1/obs/status", tags=["OBS WebSocket"])
def obs_status():
    """Retorna o estado da conexão OBS WebSocket v5, cena atual e histórico recente."""
    _app = get_app_module()

    return _app.obs_client.status()


@router.post("/api/v1/obs/connect", tags=["OBS WebSocket"])
def obs_connect(req: ObsConnectRequest):
    """Conecta ao OBS Studio via WebSocket v5 e inicia escuta de trocas de cena."""
    _app = get_app_module()

    try:
        return _app.obs_client.connect(
            host=req.host,
            port=req.port,
            password=req.password,
            scene_layout_map=req.scene_layout_map,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Falha ao conectar ao OBS WebSocket: {exc}")


@router.post("/api/v1/obs/disconnect", tags=["OBS WebSocket"])
def obs_disconnect():
    """Encerra a conexão ativa com o OBS WebSocket."""
    _app = get_app_module()

    _app.obs_client.disconnect()
    return _app.obs_client.status()


@router.post("/api/v1/obs/scene-map", tags=["OBS WebSocket"])
def obs_update_scene_map(req: ObsSceneMapRequest):
    """Atualiza o mapeamento de cenas do OBS para modos 9:16 (stacked / solo)."""
    _app = get_app_module()

    _app.obs_client.timeline.set_scene_map(req.scene_layout_map)
    return _app.obs_client.status()


@router.get("/api/v1/live/chat/status", tags=["Chat ao Vivo"])
def live_chat_status():
    """Retorna o estado atual do leitor de chat ao vivo e mensagens recentes."""
    _app = get_app_module()

    return _app.live_chat_monitor.status()


@router.post("/api/v1/live/chat/start", tags=["Chat ao Vivo"])
def live_chat_start(req: LiveChatStartRequest):
    """Inicia monitoramento de chat da Twitch (IRC anônimo) ou YouTube (pytchat)."""
    _app = get_app_module()

    mon = _app.live_chat_monitor
    mon.pre_roll_s = req.pre_roll_s
    mon.clip_duration_s = req.clip_duration_s
    mon.detector.zscore_threshold = req.zscore_threshold
    try:
        if req.platform == "twitch":
            return mon.start_twitch(req.channel_or_url)
        return mon.start_youtube(req.channel_or_url)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/v1/live/chat/stop", tags=["Chat ao Vivo"])
def live_chat_stop():
    """Encerra o monitoramento de chat ao vivo."""
    _app = get_app_module()

    return _app.live_chat_monitor.stop()


@router.get("/api/v1/live/chat/spikes", tags=["Chat ao Vivo"])
def live_chat_spikes(
    pre_roll_s: Optional[float] = Query(None, ge=0.0, le=60.0),
    clip_duration_s: Optional[float] = Query(None, ge=3.0, le=180.0),
):
    """Retorna picos de chat detectados com janelas de clipe já recuadas antes do pico."""
    _app = get_app_module()

    spikes = _app.live_chat_monitor.detect_spikes(pre_roll_s=pre_roll_s, clip_duration_s=clip_duration_s)
    return {"spikes": spikes, "count": len(spikes)}
