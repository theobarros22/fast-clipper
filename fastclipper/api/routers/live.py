"""Rotas da Central de Clipping Ao Vivo e Captura de Tela (/api/v1/studio/live/*)."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from fastclipper.api.routers import get_app_module
from fastclipper.live.screen_capture import ScreenSpec, build_screen_url, list_screen_sources
from fastclipper.live.youtube_live import SecuritySSRFError

router = APIRouter(tags=["Studio Live"])

_LIVE_RENDER_OPT_KEYS = (
    "layout",
    "facecam_rect",
    "gameplay_rect",
    "stacked_facecam_height",
    "aspect_ratio",
    "solo_align",
    "face_priority_mode",
    "burn_subtitles",
    "hook_title",
    "progress_bar",
    "enhance_voice",
    "subtitle_preset",
    "language",
    "normalize_audio",
    "watermark_text",
)


def _check_even_h(v: int) -> int:
    if v < 200 or v > 1720 or v % 2 != 0:
        raise ValueError("stacked_facecam_height deve ser um número par entre 200 e 1720.")
    return v


class LiveStartRequest(BaseModel):
    url: str = ""
    source_type: Literal["url", "screen"] = "url"
    screen_target: str = Field("desktop", max_length=200)
    screen_fps: int = Field(30, ge=10, le=60)
    screen_audio_device: Optional[str] = Field(None, max_length=200)
    screen_backend: Literal["auto", "gdigrab", "ddagrab"] = "auto"
    screen_draw_mouse: bool = True
    segment_duration_s: float = 10.0
    retention_seconds: float = 1800.0
    auto_clip: bool = False
    auto_clip_mode: Literal["auto_render", "suggest_only"] = "auto_render"
    auto_clip_duration_s: float = 25.0
    auto_clip_threshold_db: float = -12.0
    auto_clip_keywords: List[str] = []
    layout: str = "stacked"
    facecam_rect: Optional[Dict[str, Any]] = None
    gameplay_rect: Optional[Dict[str, Any]] = None
    stacked_facecam_height: int = 720
    aspect_ratio: str = "9:16"
    solo_align: Literal["left", "center", "right"] = "center"
    face_priority_mode: Optional[str] = None
    burn_subtitles: bool = False
    hook_title: Optional[str] = None
    progress_bar: bool = False
    enhance_voice: bool = False
    subtitle_preset: str = "viral_bounce"
    language: str = "pt"
    normalize_audio: bool = False
    watermark_text: Optional[str] = None

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: int) -> int:
        return _check_even_h(v)

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: str) -> str:
        return get_app_module()._check_subtitle_preset(v)

    @model_validator(mode="after")
    def _val_source(self):
        if self.source_type == "url" and not self.url.strip():
            raise ValueError("Informe a URL da live (YouTube, X, Twitch ou Kick).")
        return self


class LiveSettingsRequest(BaseModel):
    auto_clip: Optional[bool] = None
    auto_clip_mode: Optional[Literal["auto_render", "suggest_only"]] = None
    auto_clip_duration_s: Optional[float] = None
    auto_clip_threshold_db: Optional[float] = None
    auto_clip_keywords: Optional[List[str]] = None
    layout: Optional[str] = None
    facecam_rect: Optional[Dict[str, Any]] = None
    gameplay_rect: Optional[Dict[str, Any]] = None
    stacked_facecam_height: Optional[int] = None
    aspect_ratio: Optional[str] = None
    solo_align: Optional[Literal["left", "center", "right"]] = None
    face_priority_mode: Optional[str] = None
    burn_subtitles: Optional[bool] = None
    hook_title: Optional[str] = None
    progress_bar: Optional[bool] = None
    enhance_voice: Optional[bool] = None
    subtitle_preset: Optional[str] = None
    language: Optional[str] = None
    normalize_audio: Optional[bool] = None
    watermark_text: Optional[str] = None

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: Optional[int]) -> Optional[int]:
        return _check_even_h(v) if v is not None else None

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: Optional[str]) -> Optional[str]:
        return get_app_module()._check_subtitle_preset(v) if v is not None else None


class LiveMarkRequest(BaseModel):
    pre_s: float = Field(30.0, ge=3.0, le=360.0)
    post_s: float = Field(0.0, ge=0.0, le=120.0)
    titulo: Optional[str] = None
    layout: Optional[str] = None
    facecam_rect: Optional[Dict[str, Any]] = None
    gameplay_rect: Optional[Dict[str, Any]] = None
    stacked_facecam_height: Optional[int] = None
    aspect_ratio: Optional[str] = None
    solo_align: Optional[Literal["left", "center", "right"]] = None
    face_priority_mode: Optional[str] = None
    burn_subtitles: Optional[bool] = None
    hook_title: Optional[str] = None
    progress_bar: Optional[bool] = None
    enhance_voice: Optional[bool] = None
    subtitle_preset: Optional[str] = None
    language: Optional[str] = None
    normalize_audio: Optional[bool] = None
    watermark_text: Optional[str] = None

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: Optional[int]) -> Optional[int]:
        return _check_even_h(v) if v is not None else None

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: Optional[str]) -> Optional[str]:
        return get_app_module()._check_subtitle_preset(v) if v is not None else None


class LiveReplayRequest(BaseModel):
    inicio_s: Optional[float] = None
    fim_s: Optional[float] = None
    duration_s: float = Field(45.0, ge=5.0, le=300.0)
    required_start_s: Optional[float] = None


def _extract_render_opts(req: Any, include_face_state: bool = True) -> Dict[str, Any]:
    _app = get_app_module()

    opts: Dict[str, Any] = {}
    if include_face_state:
        fp_state = _app.face_priority_store.get_state()
        opts["face_priority_mode"] = getattr(req, "face_priority_mode", None) or fp_state.get("mode", "off")
        opts["target_face_embedding"] = fp_state.get("target_embedding")
    for key in _LIVE_RENDER_OPT_KEYS:
        val = getattr(req, key, None)
        if val is not None:
            opts[key] = val
    return opts


@router.post("/api/v1/studio/live/start")
def studio_live_start(req: LiveStartRequest):
    """Inicia captura contínua ao vivo (YouTube, X, Twitch, Kick ou Tela) em buffer segmentado."""
    _app = get_app_module()

    try:
        render_opts = _extract_render_opts(req, include_face_state=True)
        if req.source_type == "screen":
            source_url = build_screen_url(
                ScreenSpec(
                    target=req.screen_target,
                    fps=req.screen_fps,
                    audio_device=req.screen_audio_device,
                    backend=req.screen_backend,
                    draw_mouse=req.screen_draw_mouse,
                )
            )
        else:
            source_url = req.url
        session = _app.live_manager.start_session(
            url=source_url,
            segment_duration_s=req.segment_duration_s,
            retention_seconds=req.retention_seconds,
            auto_clip=req.auto_clip,
            auto_clip_mode=req.auto_clip_mode,
            auto_clip_duration_s=req.auto_clip_duration_s,
            auto_clip_threshold_db=req.auto_clip_threshold_db,
            auto_clip_keywords=req.auto_clip_keywords,
            default_render_opts=render_opts,
        )
        return session.get_status()
    except SecuritySSRFError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Falha ao iniciar live: {exc}")


@router.get("/api/v1/studio/screen/sources")
def studio_screen_sources():
    """Lista backends de captura, janelas abertas e dispositivos de áudio disponíveis para gravar a tela."""
    return list_screen_sources()


@router.get("/api/v1/studio/live/status")
def studio_live_status():
    """Retorna o estado atual da transmissão ao vivo, fila ativa e clipes gerados."""
    _app = get_app_module()

    return _app.live_manager.get_status()


@router.get("/api/v1/studio/live/stream.mp4")
def studio_live_monitor_stream():
    """Transmite a live em MP4 fragmentado (fMP4) para o monitor integrado no Studio."""
    _app = get_app_module()

    session = _app.live_manager.current_session
    if not session or not session.running:
        raise HTTPException(status_code=404, detail="Nenhuma transmissão ao vivo ativa no momento.")
    if session.source_type == "screen":
        raise HTTPException(status_code=409, detail="Monitor desativado na captura de tela (evita o efeito espelho).")
    return StreamingResponse(
        session.iter_preview_fmp4(),
        media_type="video/mp4",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@router.patch("/api/v1/studio/live/settings")
def studio_live_update_settings(req: LiveSettingsRequest):
    """Atualiza modo de auto-clipping, gatilhos e opções de renderização sem interromper a captura."""
    _app = get_app_module()

    render_opts = _extract_render_opts(req, include_face_state=True)
    try:
        return _app.live_manager.update_settings(
            auto_clip=req.auto_clip,
            auto_clip_mode=req.auto_clip_mode,
            auto_clip_duration_s=req.auto_clip_duration_s,
            auto_clip_threshold_db=req.auto_clip_threshold_db,
            auto_clip_keywords=req.auto_clip_keywords,
            default_render_opts=render_opts or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/v1/studio/live/mark")
def studio_live_mark(req: LiveMarkRequest):
    """Cria um corte instantâneo dos últimos segundos do buffer ou agenda marcação com janela posterior."""
    _app = get_app_module()

    render_opts = _extract_render_opts(req, include_face_state=True)
    try:
        return _app.live_manager.mark_clip(
            pre_s=req.pre_s,
            post_s=req.post_s,
            titulo=req.titulo,
            render_opts=render_opts or None,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/v1/studio/live/pending/{candidate_id}/cancel")
def studio_live_cancel_pending(candidate_id: str):
    """Cancela uma marcação ao vivo que estava aguardando janela posterior (+15s)."""
    _app = get_app_module()

    session = _app.live_manager.current_session
    if not session:
        raise HTTPException(status_code=404, detail="Nenhuma sessão ao vivo encontrada.")
    if not session.cancel_pending_mark(candidate_id):
        raise HTTPException(status_code=404, detail="Marcação pendente não encontrada ou já processada.")
    return {"cancelled": True, "candidate_id": candidate_id}


@router.post("/api/v1/studio/live/suggestions/{suggestion_id}/approve")
def studio_live_approve_suggestion(suggestion_id: str, req: Optional[LiveSettingsRequest] = None):
    """Aprova uma sugestão de corte automático e enfileira sua renderização."""
    _app = get_app_module()

    session = _app.live_manager.current_session
    if not session:
        raise HTTPException(status_code=404, detail="Nenhuma sessão ao vivo encontrada.")
    render_opts = _extract_render_opts(req, include_face_state=False) if req is not None else {}
    try:
        return session.approve_suggestion(suggestion_id, render_opts=render_opts or None)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/v1/studio/live/suggestions/{suggestion_id}/dismiss")
def studio_live_dismiss_suggestion(suggestion_id: str):
    """Descarta uma sugestão automática da live sem renderizar."""
    _app = get_app_module()

    session = _app.live_manager.current_session
    if not session or not session.dismiss_suggestion(suggestion_id):
        raise HTTPException(status_code=404, detail="Sugestão não encontrada.")
    return {"dismissed": True, "suggestion_id": suggestion_id}


@router.post("/api/v1/studio/live/clips/{filename}/approve")
def studio_live_approve_clip(filename: str):
    """Marca um clipe gerado na live como aprovado/mantido."""
    _app = get_app_module()

    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=403, detail="Nome de arquivo inválido.")
    session = _app.live_manager.current_session
    if not session or not session.approve_clip(filename):
        raise HTTPException(status_code=404, detail="Clipe não encontrado na sessão ao vivo.")
    return {"approved": True, "filename": filename}


@router.post("/api/v1/studio/live/replay")
def studio_live_extract_replay(req: LiveReplayRequest):
    """Extrai um trecho bruto do buffer da live para o player principal do Studio (ajuste fino I/O)."""
    _app = get_app_module()

    session = _app.live_manager.current_session
    if not session:
        raise HTTPException(status_code=404, detail="Nenhuma sessão ao vivo disponível.")
    dest_dir = (_app.vod_ingestor.projects_root / "proj_default" / "source").resolve()
    try:
        info = session.export_buffer_replay(
            dest_dir=dest_dir,
            inicio_s=req.inicio_s,
            fim_s=req.fim_s,
            duration_s=req.duration_s,
            required_start_s=req.required_start_s,
        )
        try:
            _app.vod_ingestor.import_local_file(
                file_path=Path(info["file_path"]),
                authorization_ref="LIVE-BUFFER-REPLAY",
                project_id="proj_default",
                title=f"Replay Live ({info['inicio_s']}s–{info['fim_s']}s)",
            )
        except Exception:
            pass
        return info
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.post("/api/v1/studio/live/stop")
def studio_live_stop():
    """Encerra a captura ao vivo atual."""
    _app = get_app_module()

    return _app.live_manager.stop_session()


@router.post("/api/v1/studio/live/cleanup")
def studio_live_cleanup():
    """Remove buffers temporários de transmissões encerradas para liberar espaço."""
    _app = get_app_module()

    return _app.live_manager.cleanup_old_buffers()
