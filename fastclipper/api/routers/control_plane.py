"""Rotas do Control Plane: Momentos, Turnos, Fila Durável e Cofre Social."""

from __future__ import annotations

import time
from dataclasses import asdict
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, status
from pydantic import BaseModel

from fastclipper.api.routers import get_app_module
from fastclipper.collaboration.models import AuthContext, EstadoMomento
from fastclipper.collaboration.service import (
    ConcurrencyConflictError,
    PermissionDeniedError,
    TenantAccessViolationError,
)
from fastclipper.social.oauth_vault import SocialPlatform

router = APIRouter()


class CreateMomentRequest(BaseModel):
    fonte_id: str
    inicio_s: float
    fim_s: float
    timestamp_fonte: float
    descricao: str = ""
    spoiler: bool = False


class AssignMomentRequest(BaseModel):
    momento_id: str
    usuario_id: str
    versao_esperada: int


class TransitionStateRequest(BaseModel):
    momento_id: str
    novo_estado: str
    versao_esperada: int


class EnqueueJobRequest(BaseModel):
    job_type: str
    params: Dict[str, Any] = {}
    idempotency_key: Optional[str] = None


class RegisterSocialAccountRequest(BaseModel):
    platform: str
    account_name: str
    access_token: str
    scopes: List[str] = ["publish_video"]
    autopost_enabled: bool = False


class KillSwitchRequest(BaseModel):
    active: bool


def _get_auth_ctx(
    x_org_id: str = Header("org_default", alias="X-Org-ID"),
    x_user_id: str = Header("user_admin", alias="X-User-ID"),
    x_role: str = Header("administrador", alias="X-Role"),
) -> AuthContext:
    _app = get_app_module()

    return _app.get_auth_context(x_org_id=x_org_id, x_user_id=x_user_id, x_role=x_role)


@router.post("/api/v1/moments", tags=["Momentos"])
def create_moment(req: CreateMomentRequest, ctx: AuthContext = Depends(_get_auth_ctx)):
    _app = get_app_module()

    try:
        m = _app.collab_service.create_moment(
            auth=ctx,
            fonte_id=req.fonte_id,
            inicio_s=req.inicio_s,
            fim_s=req.fim_s,
            timestamp_fonte=req.timestamp_fonte,
            descricao=req.descricao,
            spoiler=req.spoiler,
        )
        return m.to_dict()
    except TenantAccessViolationError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))
    except PermissionDeniedError as e:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(e))


@router.get("/api/v1/moments", tags=["Momentos"])
def list_moments(
    estado: Optional[str] = Query(None),
    ctx: AuthContext = Depends(_get_auth_ctx),
):
    _app = get_app_module()

    st = EstadoMomento(estado) if estado else None
    momentos = _app.collab_service.list_moments(auth=ctx, estado=st)
    return [m.to_dict() for m in momentos]


@router.post("/api/v1/moments/assign", tags=["Momentos"])
def assign_moment(req: AssignMomentRequest, ctx: AuthContext = Depends(_get_auth_ctx)):
    _app = get_app_module()

    try:
        m = _app.collab_service.assign_moment(
            auth=ctx,
            momento_id=req.momento_id,
            target_user_id=req.usuario_id,
            expected_version=req.versao_esperada,
        )
        return m.to_dict()
    except ConcurrencyConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except TenantAccessViolationError as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.post("/api/v1/moments/transition", tags=["Momentos"])
def transition_moment_state(req: TransitionStateRequest, ctx: AuthContext = Depends(_get_auth_ctx)):
    _app = get_app_module()

    try:
        novo_st = EstadoMomento(req.novo_estado.lower())
        m = _app.collab_service.transition_state(
            auth=ctx,
            momento_id=req.momento_id,
            new_state=novo_st,
            expected_version=req.versao_esperada,
        )
        return m.to_dict()
    except ConcurrencyConflictError as e:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(e))
    except (TenantAccessViolationError, KeyError) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(e))


@router.get("/api/v1/shifts/handoff", tags=["Turnos"])
def get_shift_handoff(
    hours: int = Query(8),
    ctx: AuthContext = Depends(_get_auth_ctx),
):
    _app = get_app_module()

    agora = time.time()
    inicio = agora - (hours * 3600)
    rel = _app.collab_service.generate_shift_handoff(auth=ctx, periodo_inicio=inicio, periodo_fim=agora)
    return asdict(rel)


@router.post("/api/v1/queue/jobs", tags=["Fila"])
def enqueue_job(req: EnqueueJobRequest, x_org_id: str = Header("org_default", alias="X-Org-ID")):
    _app = get_app_module()

    job = _app.durable_queue.enqueue(
        org_id=x_org_id,
        job_type=req.job_type,
        params=req.params,
        idempotency_key=req.idempotency_key,
    )
    return job.to_dict()


@router.get("/api/v1/queue/jobs/{job_id}", tags=["Fila"])
def get_job_status(job_id: str):
    _app = get_app_module()

    job = _app.durable_queue.get_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job não encontrado")
    return job.to_dict()


@router.post("/api/v1/queue/worker/process-next", tags=["Fila"])
def process_next_queued_job():
    """Aciona o PipelineRunner para processar o próximo trabalho da fila."""
    _app = get_app_module()

    res = _app.pipeline_runner.run_single_step()
    if not res:
        return {"processed": False, "message": "Nenhum trabalho pendente na fila."}
    return {"processed": True, "result": res.to_dict()}


@router.post("/api/v1/queue/jobs/{job_id}/dispatch", tags=["Fila"])
def dispatch_job_background(job_id: str, background_tasks: BackgroundTasks):
    """Despacha a execução de um trabalho específico em background."""
    _app = get_app_module()

    job = _app.durable_queue.get_job(job_id)
    if not job:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Job não encontrado")

    background_tasks.add_task(_app.pipeline_runner.process_job, job)
    return {"status": "dispatched", "job_id": job_id}


@router.post("/api/v1/social/accounts", tags=["Social"])
def register_social_account(
    req: RegisterSocialAccountRequest,
    x_org_id: str = Header("org_default", alias="X-Org-ID"),
):
    _app = get_app_module()

    try:
        plat = SocialPlatform(req.platform.lower())
    except ValueError:
        plat = SocialPlatform.YOUTUBE_SHORTS

    acc = _app.social_vault.register_account(
        org_id=x_org_id,
        platform=plat,
        account_name=req.account_name,
        access_token=req.access_token,
        scopes=req.scopes,
        autopost_enabled=req.autopost_enabled,
    )
    return acc.to_dict()


@router.post("/api/v1/social/kill-switch", tags=["Social"])
def set_kill_switch(req: KillSwitchRequest, x_org_id: str = Header("org_default", alias="X-Org-ID")):
    _app = get_app_module()

    _app.social_vault.set_emergency_kill_switch(org_id=x_org_id, active=req.active)
    return {"org_id": x_org_id, "kill_switch_active": req.active}
