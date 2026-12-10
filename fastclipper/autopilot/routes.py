"""Rotas da fila de aprovação do Piloto Automático (montadas no app do Studio)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel

from fastclipper.autopilot.config import AutopilotConfig, default_config_path, load_config
from fastclipper.autopilot.publisher import PublishError, publish_candidate
from fastclipper.autopilot.state import AutopilotState
from fastclipper.signals.learning import (
    default_weights_dict,
    load_weights,
    recompute_and_save_weights,
)

logger = logging.getLogger(__name__)
router = APIRouter(tags=["Piloto Automático"])

_run_lock = threading.Lock()
_last_run: Dict[str, Any] = {"running": False, "summary": None, "error": None}


def _cfg() -> AutopilotConfig:
    try:
        return load_config()
    except FileNotFoundError:
        return AutopilotConfig()  # sem config ainda: a fila funciona, publicação não


def _state() -> AutopilotState:
    return AutopilotState(_cfg().db_path)


def _recompute_weights_safe(st: AutopilotState) -> None:
    try:
        recompute_and_save_weights(st.list_labeled_features())
    except Exception as exc:
        logger.warning("Não foi possível atualizar pesos aprendidos: %s", exc)


class ApproveRequest(BaseModel):
    caption: Optional[str] = None
    platforms: Optional[List[str]] = None


@router.get("/aprovacao", response_class=HTMLResponse, include_in_schema=False)
def approval_page():
    html = Path(__file__).resolve().parents[1] / "web" / "aprovacao.html"
    return HTMLResponse(html.read_text(encoding="utf-8"))


@router.get("/api/v1/autopilot/status")
def autopilot_status():
    cfg = _cfg()
    st = _state()
    return {
        "config_found": default_config_path().is_file(),
        "config_path": str(default_config_path()),
        "inbox_dir": str(cfg.inbox_dir),
        "watchlist": [{"name": s.name, "url": s.url, "enabled": s.enabled} for s in cfg.watchlist],
        "buffer_ready": bool((cfg.buffer or {}).get("api_key")) and bool((cfg.buffer or {}).get("channels")),
        "media_host_ready": (cfg.media_host or {}).get("type") == "s3",
        "platforms": cfg.platforms,
        "counts": st.counts(),
        "recent_videos": st.list_videos(20),
        "last_run": _last_run,
    }


@router.get("/api/v1/autopilot/candidates")
def list_candidates(status: Optional[str] = Query("pendente")):
    return _state().list_candidates(status=status or None)


@router.get("/api/v1/autopilot/video/{candidate_id}")
def candidate_video(candidate_id: str):
    cand = _state().get_candidate(candidate_id)
    if not cand:
        raise HTTPException(404, "Candidato não encontrado.")
    p = Path(cand["clip_path"])
    if not p.is_file():
        raise HTTPException(404, "Arquivo do clipe não encontrado.")
    return FileResponse(str(p), media_type="video/mp4")


@router.post("/api/v1/autopilot/candidates/{candidate_id}/approve")
def approve(candidate_id: str, req: ApproveRequest):
    cfg = _cfg()
    st = AutopilotState(cfg.db_path)
    cand = st.get_candidate(candidate_id)
    if not cand:
        raise HTTPException(404, "Candidato não encontrado.")
    if cand["status"] not in ("pendente", "aprovado", "falhou"):
        raise HTTPException(409, f"Candidato já está '{cand['status']}'.")
    if req.caption is not None and req.caption.strip():
        cand = st.update_candidate(candidate_id, caption=req.caption.strip()) or cand

    platforms = req.platforms or cfg.platforms
    buffer_ready = bool((cfg.buffer or {}).get("api_key")) and bool((cfg.buffer or {}).get("channels"))
    if not buffer_ready:
        log = {"note": "Buffer não configurado: publique manualmente.", "package_zip": cand.get("package_zip")}
        import json
        updated = st.update_candidate(candidate_id, status="aprovado", publish_log=json.dumps(log, ensure_ascii=False))
        _recompute_weights_safe(st)
        return updated

    import json
    try:
        log = publish_candidate(cand, cfg.buffer, cfg.media_host, platforms)
    except PublishError as exc:
        updated = st.update_candidate(
            candidate_id, status="aprovado",
            publish_log=json.dumps({"error": str(exc)}, ensure_ascii=False),
        )
        _recompute_weights_safe(st)
        return updated
    ok = any(r.get("ok") for r in log["results"].values())
    updated = st.update_candidate(
        candidate_id, status="agendado" if ok else "falhou", publish_log=json.dumps(log, ensure_ascii=False)
    )
    if ok:
        _recompute_weights_safe(st)
    return updated


@router.post("/api/v1/autopilot/candidates/{candidate_id}/reject")
def reject(candidate_id: str):
    st = _state()
    if not st.get_candidate(candidate_id):
        raise HTTPException(404, "Candidato não encontrado.")
    updated = st.update_candidate(candidate_id, status="rejeitado")
    _recompute_weights_safe(st)
    return updated


@router.get("/api/v1/autopilot/weights")
def autopilot_weights():
    """Retorna os pesos padrão e os pesos aprendidos a partir das avaliações do piloto."""
    loaded = load_weights()
    return {
        "padrao": default_weights_dict(),
        "aprendido": loaded["weights"],
        "n": loaded["n"],
        "alpha": loaded["alpha"],
    }


@router.post("/api/v1/autopilot/run-now")
def run_now():
    """Dispara um ciclo em segundo plano (mesmo efeito do autopilot.bat)."""
    if not _run_lock.acquire(blocking=False):
        return {"started": False, "message": "Já existe um ciclo rodando."}

    def _job():
        from fastclipper.autopilot.runner import AutopilotRunner
        try:
            _last_run.update(running=True, error=None)
            _last_run["summary"] = AutopilotRunner(load_config()).run_once()
        except Exception as exc:
            logger.exception("Ciclo do piloto falhou")
            _last_run["error"] = str(exc)
        finally:
            _last_run["running"] = False
            _run_lock.release()

    threading.Thread(target=_job, daemon=True, name="autopilot-run-now").start()
    return {"started": True}


# -----------------------------------------------------------------------------
# Radar de Clipes da Comunidade (Twitch + Kick a cada 60s por views/min)
# -----------------------------------------------------------------------------

from fastclipper.autopilot.clip_radar import ClipRadar, RadarChannel  # noqa: E402

clip_radar = ClipRadar()


class RadarChannelPayload(BaseModel):
    platform: str
    channel: str
    authorization_ref: str
    enabled: bool = True


class RadarConfigRequest(BaseModel):
    channels: List[RadarChannelPayload]
    poll_interval_s: float = 60.0
    max_age_minutes: float = 60.0
    min_views: int = 5
    min_views_per_minute: float = 1.0


@router.get("/api/v1/autopilot/radar/status")
def radar_status():
    """Retorna estado do Radar de Clipes (Twitch/Kick) e clipes ranqueados por views/min."""
    return clip_radar.status()


@router.post("/api/v1/autopilot/radar/config")
def radar_configure(req: RadarConfigRequest):
    """Configura canais autorizados e limiares de velocidade do Radar de Clipes."""
    try:
        chs = [
            RadarChannel(
                platform=c.platform,
                channel=c.channel,
                authorization_ref=c.authorization_ref,
                enabled=c.enabled,
            )
            for c in req.channels
        ]
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return clip_radar.configure(
        channels=chs,
        poll_interval_s=req.poll_interval_s,
        max_age_minutes=req.max_age_minutes,
        min_views=req.min_views,
        min_views_per_minute=req.min_views_per_minute,
    )


@router.post("/api/v1/autopilot/radar/scan-now")
def radar_scan_now():
    """Executa uma varredura imediata na Twitch/Kick e devolve clipes por velocidade."""
    return clip_radar.scan_once()


@router.post("/api/v1/autopilot/radar/start")
def radar_start():
    """Inicia a varredura periódica (padrão: 60s) em segundo plano."""
    return clip_radar.start()


@router.post("/api/v1/autopilot/radar/stop")
def radar_stop():
    """Encerra a varredura periódica do Radar de Clipes."""
    return clip_radar.stop()
