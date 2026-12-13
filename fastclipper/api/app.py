"""
Servidor de API Web e Plano de Controle do Fast Clipper (FastAPI).

Fornece endpoints REST e painel web operacional com o Design System Calm Premium.
Permite monitorar ingestão, pré-verificação de mídia, aprovação de momentos,
controle de turnos, fila assíncrona durável e cofre de redes sociais.
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Header, Query, Request, status
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from fastclipper.collaboration.models import AuthContext, EstadoMomento, PapelUsuario
from fastclipper.collaboration.service import (
    CollaborationService,
    ConcurrencyConflictError,
    PermissionDeniedError,
    TenantAccessViolationError,
)
from fastclipper.export import PackageExporter, generate_post_copy
from fastclipper.ingest.precheck import MediaPrechecker
from fastclipper.ingest.vod_ingest import VodIngestor
from fastclipper.live.live_manager import LiveManager
from fastclipper.live.screen_capture import ScreenSpec, build_screen_url, list_screen_sources
from fastclipper.live.youtube_live import SecuritySSRFError
from fastclipper.layouts.config import ChannelLayoutConfig, LayoutMode, Rectangle
from fastclipper.layouts.engine import LayoutEngine
from fastclipper.layouts.facecam_detector import FacecamDetector, FacePriorityStore
from fastclipper.process.memory_guard import InsufficientMemoryError, is_out_of_memory_error
from fastclipper.queue.durable_queue import DurableTaskQueue, JobStatus
from fastclipper.rendering.encoder import HardwareEncoderManager
from fastclipper.rendering.pipeline_runner import PipelineRunner
from fastclipper.signals.moment_suggester import MomentSuggester
from fastclipper.social.oauth_vault import OAuthTokenVault, SocialPlatform
from fastclipper.storage.sqlite_store import SQLiteStore, SQLiteTaskQueue
from fastclipper.subtitles.engine import SubtitleEngine
from fastclipper.subtitles.models import WordTiming
from fastclipper.transcribe.whisper_service import WhisperTranscriptionService

BUNDLE_ROOT = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[2])).resolve()
ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[2]
)
ALLOWED_HOSTS = {"127.0.0.1", "localhost", "testserver"}


def get_allowed_input_dirs() -> List[Path]:
    dirs = [
        DATA_DIR.resolve(),
        (ROOT / "data").resolve(),
        (ROOT / "tests" / "fixtures").resolve(),
    ]
    extra = os.environ.get("FASTCLIPPER_ALLOWED_DIRS", "")
    if extra:
        for item in extra.split(os.pathsep):
            if item.strip():
                dirs.append(Path(item.strip()).resolve())
    return dirs


def validate_input_path(video_path: str) -> Path:
    """Garante que o arquivo de entrada esteja dentro das pastas locais permitidas."""
    if not video_path or not video_path.strip():
        raise HTTPException(status_code=400, detail="Caminho do vídeo não informado.")
    p = Path(video_path)
    if not p.is_absolute():
        p = ROOT / p
    resolved = p.resolve()

    allowed = get_allowed_input_dirs()
    for base in allowed:
        try:
            resolved.relative_to(base)
            return resolved
        except ValueError:
            continue

    raise HTTPException(
        status_code=403,
        detail="Acesso negado: o arquivo está fora das pastas permitidas (data/ ou tests/fixtures/).",
    )


app = FastAPI(
    title="Fast Clipper API & Control Plane",
    version="2.0.0",
    description="Plataforma local de monitoramento, clipping 9:16 e revisão editorial.",
)


@app.exception_handler(InsufficientMemoryError)
def insufficient_memory_exception_handler(request: Request, exc: InsufficientMemoryError):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


from fastclipper.autopilot.routes import router as autopilot_router  # Piloto Automático

app.include_router(autopilot_router)


@app.middleware("http")
async def local_security_guard(request: Request, call_next):
    """Protege o servidor local contra DNS rebinding e requisições cross-origin maliciosas."""
    host_header = request.headers.get("host", "")
    hostname = host_header.split(":")[0].lower()
    if hostname and hostname not in ALLOWED_HOSTS:
        return JSONResponse(status_code=403, content={"detail": "Host não permitido."})

    origin = request.headers.get("origin")
    if origin:
        from urllib.parse import urlparse
        parsed = urlparse(origin)
        if (parsed.scheme, parsed.netloc.lower()) != (request.url.scheme, host_header.lower()):
            return JSONResponse(status_code=403, content={"detail": "Origem cross-origin bloqueada."})

    return await call_next(request)

# Serviços locais persistentes (SQLite WAL) e protótipos de apoio
DATA_DIR = Path(os.environ.get("FASTCLIPPER_DATA_DIR", str(ROOT / "data"))).resolve()
DATA_DIR.mkdir(parents=True, exist_ok=True)
sqlite_store = SQLiteStore(DATA_DIR / "fastclipper.db")
collab_service = CollaborationService()
durable_queue = SQLiteTaskQueue(sqlite_store)
encoder_manager = HardwareEncoderManager()
social_vault = OAuthTokenVault()
prechecker = MediaPrechecker()
vod_ingestor = VodIngestor(store=sqlite_store, projects_root=DATA_DIR / "projects")
whisper_service = WhisperTranscriptionService(store=sqlite_store, model_name="small")
CLIPS_ROOT = DATA_DIR / "output_clips"


def _nova_pasta_de_tarefa() -> tuple[str, Path]:
    """Cria o identificador e o caminho da pasta de cortes de uma nova tarefa."""
    import time as _time
    import uuid as _uuid
    tid = f"tarefa_{_time.strftime('%Y%m%d_%H%M%S')}_{_uuid.uuid4().hex[:6]}"
    return tid, CLIPS_ROOT / tid


def _limpar_pastas_de_tarefa_vazias() -> None:
    """Remove pastas de tarefas anteriores que nunca receberam nenhum corte."""
    import shutil as _shutil
    if not CLIPS_ROOT.exists():
        return
    for pasta in CLIPS_ROOT.glob("tarefa_*"):
        if pasta.is_dir() and not any(p.is_file() for p in pasta.rglob("*")):
            _shutil.rmtree(pasta, ignore_errors=True)


_limpar_pastas_de_tarefa_vazias()
_tarefa_id, _tarefa_dir = _nova_pasta_de_tarefa()
_tarefa_atual: Dict[str, str] = {"id": _tarefa_id}
pipeline_runner = PipelineRunner(queue=durable_queue, output_dir=_tarefa_dir)
live_manager = LiveManager(
    projects_root=DATA_DIR / "projects",
    pipeline_runner=pipeline_runner,
    transcribe_fn=lambda path, lang: whisper_service.transcribe(media_path=path, language=lang, save_to_cache=False),
)
package_exporter = PackageExporter(exports_root=DATA_DIR / "exports")
subtitle_engine = SubtitleEngine()
face_priority_store = FacePriorityStore(DATA_DIR / "face_priority.json")

# Registra organização e usuário padrão para demonstração imediata
collab_service.register_organization(org_id="org_default", nome="Agência Alfa", slug="alfa")
collab_service.register_user(
    user_id="user_admin",
    org_id="org_default",
    nome="Administrador",
    email="admin@fastclipper.local",
    papel=PapelUsuario.ADMINISTRADOR,
)
default_ctx = AuthContext(
    usuario_id="user_admin",
    organizacao_id="org_default",
    papel=PapelUsuario.ADMINISTRADOR,
)
collab_service.register_channel(
    auth=default_ctx,
    canal_id="canal_principal",
    nome="Live Principal (GTA V)",
    plataforma="youtube",
    url="https://youtube.com/live/exemplo",
    autorizacao_ref="AUTH-ALFA-2026",
)
collab_service.register_source(
    auth=default_ctx,
    fonte_id="fonte_gta_01",
    canal_id="canal_principal",
    titulo="GTA V Stream Matutina",
    tipo="buffer_rolante",
    caminho_buffer="/data/buffer",
    termo_autorizacao="TERMO-AUTH-001",
)


# -----------------------------------------------------------------------------
# Pydantic Schemas
# -----------------------------------------------------------------------------

class PrecheckRequest(BaseModel):
    video_path: str
    min_duration_s: float = 10.0
    require_audio: bool = True


class CreateMomentRequest(BaseModel):
    fonte_id: str
    inicio_s: float
    fim_s: float
    timestamp_fonte: float
    descricao: str
    spoiler: bool = False


class AssignMomentRequest(BaseModel):
    momento_id: str
    usuario_id: str
    versao_esperada: int


class TransitionStateRequest(BaseModel):
    momento_id: str
    novo_estado: str
    versao_esperada: int
    motivo_rejeicao: Optional[str] = None


class EnqueueJobRequest(BaseModel):
    job_type: str
    params: Dict[str, Any]
    idempotency_key: Optional[str] = None


class RegisterSocialAccountRequest(BaseModel):
    platform: str
    account_name: str
    access_token: str
    scopes: List[str] = ["upload"]
    autopost_enabled: bool = False


class KillSwitchRequest(BaseModel):
    active: bool


VALID_SUBTITLE_PRESETS = {"viral_bounce", "minimal_clean", "cinema_editorial"}


def _check_even_facecam_height(v: int) -> int:
    if v < 200 or v > 1720 or v % 2 != 0:
        raise ValueError("stacked_facecam_height deve ser um número par entre 200 e 1720.")
    return v


def _check_subtitle_preset(v: str) -> str:
    val = (v or "").strip().lower()
    if val not in VALID_SUBTITLE_PRESETS:
        raise ValueError(f"subtitle_preset inválido: '{v}'. Use: {sorted(VALID_SUBTITLE_PRESETS)}.")
    return val


class StudioRenderRequest(BaseModel):
    video_path: str
    inicio_s: float = Field(ge=0.0)
    fim_s: float = Field(gt=0.0)
    layout: str = "solo"
    facecam_rect: Optional[Dict[str, int]] = None
    gameplay_rect: Optional[Dict[str, int]] = None
    stacked_facecam_height: int = 720
    aspect_ratio: str = "9:16"
    solo_align: Literal["left", "center", "right"] = "center"
    face_priority_mode: Optional[str] = None
    focus_center_x_ratio: Optional[float] = None
    subtitle_text: Optional[str] = None
    edited_clip_text: Optional[str] = None
    hook_title: Optional[str] = None
    words: Optional[List[Dict[str, Any]]] = None
    subtitles_are_absolute: bool = False
    subtitle_preset: str = "viral_bounce"
    burn_subtitles: bool = True
    progress_bar: bool = False
    enhance_voice: bool = False
    normalize_audio: bool = False
    watermark_text: Optional[str] = None
    dynamic_scene_switch: bool = False

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: int) -> int:
        return _check_even_facecam_height(v)

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: str) -> str:
        return _check_subtitle_preset(v)

    @model_validator(mode="after")
    def _val_bounds(self) -> "StudioRenderRequest":
        if self.fim_s <= self.inicio_s:
            raise ValueError("fim_s deve ser maior que inicio_s.")
        return self


class ImportSourceRequest(BaseModel):
    video_path: str
    authorization_ref: str
    project_id: str = "proj_default"
    title: Optional[str] = None


class DownloadSourceRequest(BaseModel):
    url: str
    authorization_ref: str
    project_id: str = "proj_default"
    title: Optional[str] = None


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
    subtitle_preset: str = "minimal_clean"
    language: str = "pt"
    normalize_audio: bool = False
    watermark_text: Optional[str] = None

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: int) -> int:
        return _check_even_facecam_height(v)

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: str) -> str:
        return _check_subtitle_preset(v)

    @model_validator(mode="after")
    def _val_source(self) -> "LiveStartRequest":
        if self.source_type == "url" and not self.url.strip():
            raise ValueError("Informe a URL da live (YouTube, X, Twitch ou Kick).")
        return self


class LiveMarkRequest(BaseModel):
    pre_s: float = 25.0
    post_s: float = 0.0
    titulo: str = "Corte ao Vivo"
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
        return _check_even_facecam_height(v) if v is not None else None

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: Optional[str]) -> Optional[str]:
        return _check_subtitle_preset(v) if v is not None else None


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


class RealignWordsRequest(BaseModel):
    words: List[Dict[str, Any]]
    edited_text: str
    inicio_s: float = Field(0.0, ge=0.0)
    fim_s: Optional[float] = Field(None, gt=0.0)


class LiveReplayRequest(BaseModel):
    inicio_s: Optional[float] = Field(None, ge=0.0)
    fim_s: Optional[float] = Field(None, gt=0.0)
    duration_s: float = Field(45.0, ge=3.0, le=1800.0)
    required_start_s: Optional[float] = Field(None, ge=0.0)


class TranscribeRequest(BaseModel):
    video_path: Optional[str] = None
    source_id: Optional[str] = None
    language: Optional[str] = "pt"
    model_name: Optional[str] = None
    force_retranscribe: bool = False
    engine: Literal["auto", "whisper", "youtube"] = "auto"


class PreviewFrameRequest(BaseModel):
    video_path: str
    timestamp_s: float = 0.0
    detect_facecam: bool = True


class AnalyzeScenesRequest(BaseModel):
    video_path: str
    inicio_s: float = Field(ge=0.0)
    fim_s: float = Field(gt=0.0)
    facecam_rect: Dict[str, int]
    threshold: float = Field(0.35, ge=0.05, le=0.95)

    @model_validator(mode="after")
    def _val_bounds(self) -> "AnalyzeScenesRequest":
        if self.fim_s <= self.inicio_s:
            raise ValueError("fim_s deve ser maior que inicio_s.")
        return self


class PreviewLayoutRequest(BaseModel):
    video_path: str
    timestamp_s: float = 0.0
    layout: str = "solo"
    facecam_rect: Optional[Dict[str, int]] = None
    gameplay_rect: Optional[Dict[str, int]] = None
    stacked_facecam_height: int = 720


class ChannelPresetRequest(BaseModel):
    channel_id: str
    name: str
    layout_mode: str = "solo"
    facecam_rect: Optional[Dict[str, int]] = None
    gameplay_rect: Optional[Dict[str, int]] = None
    hud_protected_zones: List[Dict[str, int]] = []
    stacked_facecam_height: int = 720


class SuggestMomentsRequest(BaseModel):
    video_path: str
    words: Optional[List[Dict[str, Any]]] = None
    target_duration_s: float = Field(25.0, ge=1.0)
    top_k: int = Field(5, ge=1, le=50)


class BatchRenderItem(BaseModel):
    inicio_s: float = Field(ge=0.0)
    fim_s: float = Field(gt=0.0)
    hook_title: Optional[str] = None
    edited_clip_text: Optional[str] = None

    @model_validator(mode="after")
    def _val_bounds(self) -> "BatchRenderItem":
        if self.fim_s <= self.inicio_s:
            raise ValueError("fim_s deve ser maior que inicio_s.")
        return self


class BatchRenderRequest(BaseModel):
    video_path: str
    items: List[BatchRenderItem]
    layout: str = "solo"
    facecam_rect: Optional[Dict[str, int]] = None
    gameplay_rect: Optional[Dict[str, int]] = None
    stacked_facecam_height: int = 720
    aspect_ratio: str = "9:16"
    solo_align: Literal["left", "center", "right"] = "center"
    face_priority_mode: Optional[str] = None
    words: Optional[List[Dict[str, Any]]] = None
    subtitles_are_absolute: bool = False
    subtitle_preset: str = "viral_bounce"
    burn_subtitles: bool = True
    hook_title: Optional[str] = None
    progress_bar: bool = False
    enhance_voice: bool = False
    normalize_audio: bool = False
    watermark_text: Optional[str] = None
    dynamic_scene_switch: bool = False

    @field_validator("stacked_facecam_height")
    @classmethod
    def _val_h(cls, v: int) -> int:
        return _check_even_facecam_height(v)

    @field_validator("subtitle_preset")
    @classmethod
    def _val_preset(cls, v: str) -> str:
        return _check_subtitle_preset(v)


class FacePriorityUpdateRequest(BaseModel):
    mode: Optional[Literal["off", "auto_speaker", "target_face", "largest_face"]] = None
    target_name: Optional[str] = None
    target_embedding: Optional[List[float]] = None
    target_thumbnail: Optional[str] = None
    clear_target: bool = False
    auto_boost_moments: Optional[bool] = None


class DetectFacesRequest(BaseModel):
    video_path: Optional[str] = None
    timestamp_s: float = 0.0
    use_live_buffer: bool = False


class GenerateCopyRequest(BaseModel):
    transcript_text: str
    platform: str = "tiktok"
    channel_name: Optional[str] = None
    use_llm: bool = False


class ExportPackageRequest(BaseModel):
    clip_filename: str
    platform: str = "tiktok"
    title: str
    description: str
    hashtags: List[str] = []
    words: Optional[List[Dict[str, Any]]] = None
    cover_timestamp_s: float = Field(0.5, ge=0.0)
    inicio_s: float = Field(0.0, ge=0.0)
    fim_s: Optional[float] = Field(None, gt=0.0)


class ClipResultRequest(BaseModel):
    clip_filename: str
    platform: Literal["tiktok", "shorts", "reels", "youtube", "x"]
    post_url: Optional[str] = None
    views_24h: int = Field(0, ge=0)
    views_7d: int = Field(0, ge=0)
    revenue_brl: float = Field(0.0, ge=0.0)
    layout_mode: Optional[str] = None
    subtitle_preset: Optional[str] = None
    channel_id: Optional[str] = None
    notes: Optional[str] = None


# Helper para extrair contexto de autenticação de headers
def get_auth_context(
    x_org_id: str = Header("org_default", alias="X-Org-ID"),
    x_user_id: str = Header("user_admin", alias="X-User-ID"),
    x_role: str = Header("administrador", alias="X-Role"),
) -> AuthContext:
    try:
        papel = PapelUsuario(x_role.lower())
    except ValueError:
        papel = PapelUsuario.EDITOR
    return AuthContext(usuario_id=x_user_id, organizacao_id=x_org_id, papel=papel)


# -----------------------------------------------------------------------------
# Rotas de Diagnóstico e Sistema
# -----------------------------------------------------------------------------

@app.get("/health", tags=["Sistema"])
def health_check():
    return {"status": "ok", "service": "Fast Clipper API", "version": "2.0.0"}


@app.get("/api/v1/status", tags=["Sistema"])
def system_status():
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    active_encoder = encoder_manager.get_encoder()
    cuda_available = False
    try:
        import ctranslate2

        cuda_available = ctranslate2.get_cuda_device_count() > 0
    except Exception:
        pass

    return {
        "status": "healthy",
        "ffmpeg": {"installed": ffmpeg_bin is not None, "path": ffmpeg_bin},
        "ffprobe": {"installed": ffprobe_bin is not None, "path": ffprobe_bin},
        "hardware_encoder": active_encoder,
        "nvenc_available": "nvenc" in str(active_encoder).lower(),
        "cuda_available": cuda_available,
        "python_version": sys.version.split()[0],
        "time": time.time(),
    }


@app.post("/api/v1/precheck", tags=["Mídia"])
def run_media_precheck(req: PrecheckRequest):
    safe_path = validate_input_path(req.video_path)
    checker = MediaPrechecker(min_duration_s=req.min_duration_s)
    res = checker.probe(safe_path, require_audio=req.require_audio)
    return res.to_dict()


# -----------------------------------------------------------------------------
# -----------------------------------------------------------------------------
# Rotas do Control Plane extraídas para fastclipper/api/routers/control_plane.py
# -----------------------------------------------------------------------------

# -----------------------------------------------------------------------------
# Rotas do Fast Clipper Studio Local (Cortes, Player e Renderização Imediata)
# -----------------------------------------------------------------------------

@app.get("/api/v1/studio/clips", tags=["Studio"])
def list_studio_clips():
    """Lista todos os clipes renderizados disponíveis no diretório de saída."""
    out_dir = pipeline_runner.output_dir
    if not out_dir.exists():
        return []
    arquivos = list(out_dir.glob("*.mp4"))
    arquivos.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    res = []
    for f in arquivos:
        st = f.stat()
        res.append({
            "filename": f.name,
            "path": str(f.resolve()),
            "size_mb": round(st.st_size / (1024 * 1024), 2),
            "modified_at": st.st_mtime,
            "download_url": f"/api/v1/studio/video/{f.name}",
        })
    return res


@app.get("/api/v1/studio/tasks/current", tags=["Studio"])
def current_studio_task():
    """Identifica a tarefa ativa: todos os cortes listados pertencem só a ela."""
    return {"task_id": _tarefa_atual["id"], "output_dir": str(pipeline_runner.output_dir)}


@app.post("/api/v1/studio/tasks/new", tags=["Studio"])
def new_studio_task():
    """Abre uma tarefa nova e vazia: nova pasta de cortes e sessão de live zerada."""
    if not live_manager.reset_session():
        raise HTTPException(status_code=409, detail="Há uma live em andamento: pare a live antes de abrir uma nova tarefa.")
    tid, pasta = _nova_pasta_de_tarefa()
    pipeline_runner.set_output_dir(pasta)
    _tarefa_atual["id"] = tid
    return {"task_id": tid, "output_dir": str(pasta)}


@app.get("/api/v1/studio/video/{filename}", tags=["Studio"])
def stream_studio_clip(filename: str):
    """Serve um clipe de vídeo renderizado para reprodução ou download."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=403, detail="Nome de arquivo inválido.")
    out_dir = pipeline_runner.output_dir.resolve()
    caminho = (out_dir / filename).resolve()
    if caminho.parent != out_dir:
        raise HTTPException(status_code=403, detail="Acesso negado fora da pasta de saída.")
    if not caminho.is_file():
        raise HTTPException(status_code=404, detail="Clipe não encontrado")
    return FileResponse(str(caminho), media_type="video/mp4", filename=filename)


@app.delete("/api/v1/studio/clips/{filename}", tags=["Studio"])
def delete_studio_clip(filename: str):
    """Remove um clipe renderizado do diretório de saída (e limpa registro da live se houver)."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=403, detail="Nome de arquivo inválido.")
    out_dir = pipeline_runner.output_dir.resolve()
    caminho = (out_dir / filename).resolve()
    if caminho.parent != out_dir:
        raise HTTPException(status_code=403, detail="Acesso negado fora da pasta de saída.")
    if not caminho.is_file():
        raise HTTPException(status_code=404, detail="Clipe não encontrado.")
    caminho.unlink()
    ass_companion = (out_dir / f"{caminho.stem}_subs.ass").resolve()
    if ass_companion.parent == out_dir and ass_companion.is_file():
        ass_companion.unlink(missing_ok=True)
    live_manager.remove_clip_entry(filename)
    return {"deleted": True, "filename": filename}


@app.get("/api/v1/studio/source-video", tags=["Studio"])
def stream_source_video(path: str = Query(...)):
    """Serve o vídeo fonte autorizado para reprodução e marcação I/O no Studio."""
    safe_path = validate_input_path(path)
    if not safe_path.is_file():
        raise HTTPException(status_code=404, detail="Vídeo fonte não encontrado.")
    return FileResponse(str(safe_path), media_type="video/mp4", filename=safe_path.name)


@app.post("/api/v1/studio/sources/import", tags=["Studio"])
def studio_import_source(req: ImportSourceRequest):
    """Importa um arquivo de vídeo local autorizado e registra no SQLite."""
    safe_path = validate_input_path(req.video_path)
    try:
        return vod_ingestor.import_local_file(
            file_path=safe_path,
            authorization_ref=req.authorization_ref,
            project_id=req.project_id,
            title=req.title,
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/v1/studio/sources/upload", tags=["Studio"])
async def studio_upload_source(
    request: Request,
    filename: str = Query(...),
    authorization_ref: str = Query("ARQUIVO-LOCAL"),
    project_id: str = Query("proj_default"),
):
    """Recebe upload binário em streaming do computador, valida e registra no projeto."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", (project_id or "").strip()):
        raise HTTPException(status_code=400, detail="project_id inválido.")

    raw_name = Path(filename).name
    if not raw_name or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Nome de arquivo inválido.")

    ext = Path(raw_name).suffix.lower()
    if ext not in {".mp4", ".mov", ".mkv", ".webm", ".avi", ".ts"}:
        raise HTTPException(status_code=400, detail=f"Formato não suportado para upload: {ext}")

    safe_name = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_name).strip("._") or f"upload{ext}"
    if not safe_name.lower().endswith(ext):
        safe_name = f"{safe_name}{ext}"

    projects_root = vod_ingestor.projects_root.resolve()
    dest_dir = (projects_root / project_id / "source").resolve()
    if not dest_dir.is_relative_to(projects_root):
        raise HTTPException(status_code=403, detail="Destino de upload fora da pasta de projetos.")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = (dest_dir / f"{int(time.time())}_{safe_name}").resolve()
    if dest_path.parent != dest_dir or not dest_path.is_relative_to(projects_root):
        raise HTTPException(status_code=403, detail="Destino de upload inválido.")

    max_bytes = int(os.environ.get("FASTCLIPPER_MAX_UPLOAD_BYTES", str(2 * 1024 * 1024 * 1024)))
    part_path = dest_path.with_suffix(dest_path.suffix + ".part")
    total_bytes = 0
    try:
        with open(part_path, "wb") as out_f:
            async for chunk in request.stream():
                if chunk:
                    total_bytes += len(chunk)
                    if total_bytes > max_bytes:
                        raise HTTPException(status_code=413, detail="Arquivo excede o limite máximo de upload.")
                    out_f.write(chunk)

        if total_bytes == 0:
            raise HTTPException(status_code=400, detail="Arquivo enviado está vazio.")

        part_path.replace(dest_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise

    try:
        return vod_ingestor.import_local_file(
            file_path=dest_path,
            authorization_ref=authorization_ref,
            project_id=project_id,
            title=Path(raw_name).stem,
        )
    except (ValueError, FileNotFoundError) as exc:
        dest_path.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/v1/studio/sources/download", tags=["Studio"])
def studio_download_source(req: DownloadSourceRequest):
    """Baixa um VOD autorizado via yt-dlp com guarda SSRF e registra no SQLite."""
    try:
        return vod_ingestor.download_from_url(
            url=req.url,
            authorization_ref=req.authorization_ref,
            project_id=req.project_id,
            title=req.title,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class DownloadRangeItem(BaseModel):
    inicio_s: float = Field(ge=0.0)
    fim_s: float = Field(gt=0.0)

    @model_validator(mode="after")
    def _val_bounds(self) -> "DownloadRangeItem":
        if self.fim_s <= self.inicio_s:
            raise ValueError("fim_s deve ser maior que inicio_s.")
        return self


class DownloadRangesRequest(BaseModel):
    url: str
    ranges: List[DownloadRangeItem] = Field(min_length=1, max_length=20)
    authorization_ref: str
    project_id: str = "proj_default"
    title: Optional[str] = None
    padding_s: float = Field(1.0, ge=0.0, le=10.0)


@app.post("/api/v1/studio/sources/download-audio", tags=["Studio"])
def studio_download_audio_only(req: DownloadSourceRequest):
    """Etapa 1 do download inteligente: baixa apenas o áudio para transcrever e sugerir momentos."""
    try:
        return vod_ingestor.download_audio_only(
            url=req.url,
            authorization_ref=req.authorization_ref,
            project_id=req.project_id,
            title=req.title,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/v1/studio/sources/download-ranges", tags=["Studio"])
def studio_download_ranges(req: DownloadRangesRequest):
    """Etapa 2 do download inteligente: baixa em vídeo apenas os intervalos escolhidos."""
    try:
        clips = vod_ingestor.download_ranges(
            url=req.url,
            ranges=[(r.inicio_s, r.fim_s) for r in req.ranges],
            authorization_ref=req.authorization_ref,
            project_id=req.project_id,
            title=req.title,
            padding_s=req.padding_s,
        )
        return {"clips": clips, "count": len(clips)}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.get("/api/v1/studio/sources", tags=["Studio"])
def studio_list_sources(project_id: Optional[str] = Query(None)):
    """Lista todas as fontes de vídeo registradas no SQLite."""
    return sqlite_store.list_sources(project_id=project_id)


@app.post("/api/v1/studio/transcribe", tags=["Studio"])
def studio_transcribe_source(req: TranscribeRequest):
    """Transcreve o vídeo via legendas do YouTube (json3) ou faster-whisper (CUDA/CPU)."""
    from fastclipper.ingest.vod_ingest import compute_file_sha256
    from fastclipper.live.youtube_live import YouTubeLiveIngestor
    from fastclipper.transcribe.youtube_captions import fetch_youtube_words, load_caption_meta

    file_sha256: Optional[str] = None
    source_row: Optional[Dict[str, Any]] = None
    if req.source_id:
        source_row = sqlite_store.get_source(req.source_id)
        if not source_row:
            raise HTTPException(status_code=404, detail="Fonte não encontrada.")
        target_path = Path(source_row["file_path"])
        file_sha256 = source_row["file_sha256"]
    elif req.video_path:
        target_path = validate_input_path(req.video_path)
    else:
        raise HTTPException(status_code=400, detail="Informe 'source_id' ou 'video_path'.")

    caption_meta = load_caption_meta(target_path) or {}
    caption_url = caption_meta.get("caption_url")
    caption_lang = caption_meta.get("caption_lang") or req.language or "pt"
    origin_url = caption_meta.get("origin_url") or (source_row.get("origin_url") if source_row else None)
    is_youtube_source = bool(
        caption_url
        and (
            not origin_url
            or YouTubeLiveIngestor.detect_platform(str(origin_url)) == "youtube"
        )
    )

    def _build_youtube_response(yt_words: List[Any]) -> Dict[str, Any]:
        sha = file_sha256 or (compute_file_sha256(target_path) if target_path.is_file() else "")
        words_dicts = [w.to_dict() for w in yt_words]
        total_dur = round(max((w["end_s"] for w in words_dicts), default=0.0), 3)
        full_text = " ".join(w["word"] for w in words_dicts).strip()
        return {
            "file_sha256": sha,
            "language": str(caption_lang).split("-")[0] if caption_lang else (req.language or "pt"),
            "model_name": "youtube-json3",
            "duration_s": total_dur,
            "words": words_dicts,
            "full_text": full_text,
            "from_cache": False,
            "device": "youtube",
            "engine": "youtube",
        }

    if req.engine == "youtube":
        if not is_youtube_source or not caption_url:
            raise HTTPException(
                status_code=422,
                detail="Esta fonte não possui faixa de legendas do YouTube disponível.",
            )
        yt_words = fetch_youtube_words(str(caption_url))
        if yt_words is None:
            raise HTTPException(
                status_code=422,
                detail="Não foi possível baixar ou interpretar as legendas do YouTube para esta fonte.",
            )
        return _build_youtube_response(yt_words)

    if req.engine == "auto" and is_youtube_source and caption_url:
        yt_words = fetch_youtube_words(str(caption_url))
        if yt_words is not None:
            return _build_youtube_response(yt_words)

    try:
        res = whisper_service.transcribe(
            media_path=target_path,
            file_sha256=file_sha256,
            language=req.language,
            model_name=req.model_name,
            force_retranscribe=req.force_retranscribe,
        )
        return {**res, "engine": "whisper"}
    except InsufficientMemoryError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        if is_out_of_memory_error(str(exc)):
            raise HTTPException(status_code=503, detail=str(exc))
        raise HTTPException(status_code=400, detail=f"Erro na transcrição: {exc}")


@app.post("/api/v1/studio/preview-frame", tags=["Studio"])
def studio_preview_frame(req: PreviewFrameRequest):
    """Extrai um frame original da mídia e sugere o retângulo inicial de Facecam."""
    safe_path = validate_input_path(req.video_path)
    previews_dir = pipeline_runner.output_dir / "_previews"
    previews_dir.mkdir(parents=True, exist_ok=True)
    img_name = f"src_{int(time.time() * 1000)}.jpg"
    img_path = previews_dir / img_name

    engine = LayoutEngine()
    try:
        info = engine.extract_source_frame(safe_path, req.timestamp_s, img_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    suggestion = None
    if req.detect_facecam:
        detector = FacecamDetector()
        target_emb = face_priority_store.get_state().get("target_embedding")
        suggestion = detector.detect_from_image(
            img_path,
            info["source_width"],
            info["source_height"],
            target_embedding=target_emb,
        )

    return {
        "image_url": f"/api/v1/studio/preview-image/{img_name}",
        "source_width": info["source_width"],
        "source_height": info["source_height"],
        "timestamp_s": info["timestamp_s"],
        "facecam_suggestion": suggestion,
    }


@app.get("/api/v1/studio/faces/priority", tags=["Studio Face Priority"])
def studio_get_face_priority():
    """Retorna a configuração atual de reconhecimento facial e pessoa em destaque."""
    return face_priority_store.get_state()


@app.post("/api/v1/studio/faces/priority", tags=["Studio Face Priority"])
def studio_set_face_priority(req: FacePriorityUpdateRequest):
    """Atualiza o modo de prioridade facial e/ou salva a assinatura do rosto prioritário."""
    state = face_priority_store.update(
        mode=req.mode,
        target_name=req.target_name,
        target_embedding=req.target_embedding,
        target_thumbnail=req.target_thumbnail,
        clear_target=req.clear_target,
        auto_boost_moments=req.auto_boost_moments,
    )
    session = live_manager.current_session
    if session:
        session.update_settings(
            default_render_opts={
                "face_priority_mode": state["mode"],
                "target_face_embedding": state.get("target_embedding"),
            }
        )
    return state


@app.post("/api/v1/studio/faces/detect", tags=["Studio Face Priority"])
def studio_detect_faces(req: DetectFacesRequest):
    """Detecta todos os rostos no frame do vídeo ou no último segmento da live ativa."""
    target_video: Optional[Path] = None
    ts = req.timestamp_s

    if req.use_live_buffer or not (req.video_path or "").strip():
        session = live_manager.current_session
        if session and session.segments_dir.is_dir():
            segs = sorted(session.segments_dir.glob("seg_*.ts"))
            if len(segs) >= 2:
                target_video = segs[-2]
            elif len(segs) == 1:
                target_video = segs[0]
            ts = 0.5

    if target_video is None:
        if not req.video_path or not req.video_path.strip():
            raise HTTPException(
                status_code=400,
                detail="Informe um vídeo local ou inicie uma transmissão ao vivo para detectar rostos na cena.",
            )
        target_video = validate_input_path(req.video_path)

    previews_dir = pipeline_runner.output_dir / "_previews"
    previews_dir.mkdir(parents=True, exist_ok=True)
    img_name = f"faces_{int(time.time() * 1000)}.jpg"
    img_path = previews_dir / img_name

    engine = LayoutEngine()
    try:
        info = engine.extract_source_frame(target_video, ts, img_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Falha ao extrair frame para detecção facial: {exc}")

    detector = FacecamDetector()
    target_emb = face_priority_store.get_state().get("target_embedding")
    res = detector.detect_from_image(
        img_path,
        info["source_width"],
        info["source_height"],
        target_embedding=target_emb,
    )
    return {
        "image_url": f"/api/v1/studio/preview-image/{img_name}",
        "source_width": info["source_width"],
        "source_height": info["source_height"],
        "timestamp_s": info["timestamp_s"],
        **res,
    }


@app.post("/api/v1/studio/faces/upload-reference", tags=["Studio Face Priority"])
async def studio_upload_reference_face(
    request: Request,
    name: str = Query("Destaque Principal"),
):
    """Recebe uma foto de referência da pessoa que terá destaque, extrai o embedding facial e ativa prioridade."""
    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="Nenhuma imagem enviada.")
    if len(raw_bytes) > 15 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Imagem excede o limite de 15 MB.")

    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
    except ImportError:
        raise HTTPException(status_code=500, detail="OpenCV não disponível no servidor.")

    arr = np.frombuffer(raw_bytes, dtype=np.uint8)
    img_bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img_bgr is None:
        raise HTTPException(status_code=400, detail="Formato de imagem inválido. Use JPG, PNG ou WebP.")

    detector = FacecamDetector()
    faces = detector.detect_faces_in_frame(img_bgr, include_thumbnails=True)
    if not faces:
        raise HTTPException(
            status_code=400,
            detail="Nenhum rosto nítido foi detectado na foto enviada. Escolha uma foto frontal onde o rosto apareça claramente.",
        )

    best = faces[0]
    state = face_priority_store.update(
        mode="target_face",
        target_name=name,
        target_embedding=best["embedding"],
        target_thumbnail=best["thumbnail_data_url"],
    )
    session = live_manager.current_session
    if session:
        session.update_settings(
            default_render_opts={
                "face_priority_mode": state["mode"],
                "target_face_embedding": state.get("target_embedding"),
            }
        )
    return {
        "registered": True,
        "faces_found": len(faces),
        "selected_face": {k: v for k, v in best.items() if k != "embedding"},
        "priority_state": state,
    }


@app.post("/api/v1/studio/preview-layout", tags=["Studio"])
def studio_preview_layout(req: PreviewLayoutRequest):
    """Gera uma prévia 1080x1920 aplicando o layout Solo ou Empilhado com as caixas atuais."""
    safe_path = validate_input_path(req.video_path)
    previews_dir = pipeline_runner.output_dir / "_previews"
    previews_dir.mkdir(parents=True, exist_ok=True)
    img_name = f"layout_{int(time.time() * 1000)}.jpg"
    img_path = previews_dir / img_name

    mode = LayoutMode.STACKED if req.layout.lower() == "stacked" else LayoutMode.SOLO
    try:
        fc = Rectangle(**req.facecam_rect) if req.facecam_rect else None
        gp = Rectangle(**req.gameplay_rect) if req.gameplay_rect else None
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Retângulo de enquadramento inválido: {exc}")
    cfg = ChannelLayoutConfig(
        channel_id="preview",
        mode=mode,
        facecam_rect=fc,
        gameplay_rect=gp,
        stacked_facecam_height=req.stacked_facecam_height,
    )

    engine = LayoutEngine()
    try:
        engine.generate_preview(safe_path, req.timestamp_s, cfg, img_path)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    return {"image_url": f"/api/v1/studio/preview-image/{img_name}"}


@app.post("/api/v1/studio/layouts/analyze-scenes", tags=["Studio"])
def studio_analyze_scene_layouts(req: AnalyzeScenesRequest):
    """Analisa trocas de cena no intervalo do clipe e planeja segmentos STACKED vs SOLO."""
    safe_path = validate_input_path(req.video_path)
    try:
        fc = Rectangle(**req.facecam_rect)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Retângulo de facecam inválido: {exc}")

    from fastclipper.layouts.scene_detector import SceneDetector

    engine = LayoutEngine()
    try:
        source_w, source_h = engine.get_source_dimensions(safe_path)
        detector = SceneDetector()
        segments = detector.plan_dynamic_layout_segments(
            video_path=safe_path,
            start_s=req.inicio_s,
            duration_s=req.fim_s - req.inicio_s,
            facecam_rect=fc,
            source_w=source_w,
            source_h=source_h,
            threshold=req.threshold,
        )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    seg_dicts = [s.to_dict() for s in segments]
    modes = {s["mode"] for s in seg_dicts}
    return {
        "segments": seg_dicts,
        "has_switch": len(seg_dicts) > 1 or ("solo" in modes),
        "source_width": source_w,
        "source_height": source_h,
    }


@app.get("/api/v1/studio/preview-image/{filename}", tags=["Studio"])
def studio_get_preview_image(filename: str):
    """Serve uma imagem de prévia gerada pelo Studio."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=403, detail="Nome de arquivo inválido.")
    previews_dir = (pipeline_runner.output_dir / "_previews").resolve()
    caminho = (previews_dir / filename).resolve()
    if caminho.parent != previews_dir:
        raise HTTPException(status_code=403, detail="Acesso negado fora da pasta de prévias.")
    if not caminho.is_file():
        raise HTTPException(status_code=404, detail="Imagem de prévia não encontrada.")
    return FileResponse(str(caminho), media_type="image/jpeg", filename=filename)


@app.get("/api/v1/studio/presets", tags=["Studio"])
def studio_list_presets():
    """Lista presets de layout salvos por canal no SQLite."""
    return sqlite_store.list_channel_presets()


@app.post("/api/v1/studio/presets", tags=["Studio"])
def studio_save_preset(req: ChannelPresetRequest):
    """Salva ou atualiza o preset de enquadramento (Facecam/Gameplay/HUD protegido) de um canal."""
    return sqlite_store.save_channel_preset(
        channel_id=req.channel_id,
        name=req.name,
        layout_mode=req.layout_mode,
        facecam_rect=req.facecam_rect,
        gameplay_rect=req.gameplay_rect,
        stacked_facecam_height=req.stacked_facecam_height,
        hud_protected_zones=req.hud_protected_zones,
    )


@app.get("/api/v1/studio/presets/{channel_id}", tags=["Studio"])
def studio_get_preset(channel_id: str):
    """Recupera o preset de layout de um canal específico."""
    preset = sqlite_store.get_channel_preset(channel_id)
    if not preset:
        raise HTTPException(status_code=404, detail="Preset de canal não encontrado.")
    return preset


@app.delete("/api/v1/studio/presets/{channel_id}", tags=["Studio"])
def studio_delete_preset(channel_id: str):
    """Remove um preset de canal salvo no SQLite."""
    if not sqlite_store.delete_channel_preset(channel_id):
        raise HTTPException(status_code=404, detail="Preset de canal não encontrado.")
    return {"deleted": True, "channel_id": channel_id}


@app.post("/api/v1/studio/suggest-moments", tags=["Studio"])
def studio_suggest_moments(req: SuggestMomentsRequest):
    """Sugere e ranqueia momentos com base em áudio, palavras-chave e fronteiras de frase."""
    safe_path = validate_input_path(req.video_path)
    probe = MediaPrechecker(min_duration_s=1.0).probe(safe_path, require_audio=False)
    if not probe.is_valid:
        raise HTTPException(status_code=400, detail=probe.message)

    suggester = MomentSuggester()
    fp_state = face_priority_store.get_state()
    use_face_boost = bool(fp_state.get("auto_boost_moments", True) and fp_state.get("mode") != "off")
    try:
        suggestions = suggester.suggest(
            video_path=safe_path,
            duration_s=probe.duration_s or 10.0,
            words=req.words,
            target_duration_s=req.target_duration_s,
            top_k=req.top_k,
            target_face_embedding=fp_state.get("target_embedding") if use_face_boost else None,
            boost_by_face=use_face_boost,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {
        "suggestions": suggestions,
        "duration_s": probe.duration_s,
        "warning": suggester.last_warning,
    }


@app.post("/api/v1/studio/realign-words", tags=["Studio"])
def studio_realign_words(req: RealignWordsRequest):
    """Realinha timestamps de palavras quando o operador edita o texto transcrito."""
    parsed_words = [
        WordTiming(
            word=str(w.get("word", "")),
            start_s=float(w.get("start_s", 0.0)),
            end_s=float(w.get("end_s", 0.0)),
        )
        for w in req.words
        if w.get("word") is not None
    ]
    realigned = subtitle_engine.realign_edited_words(
        words=parsed_words,
        edited_text=req.edited_text,
        clip_start_s=req.inicio_s,
        clip_end_s=req.fim_s,
    )
    return {
        "words": [w.to_dict() for w in realigned],
        "count": len(realigned),
    }


@app.post("/api/v1/studio/render-batch", tags=["Studio"])
def studio_render_batch(req: BatchRenderRequest, background_tasks: BackgroundTasks):
    """Enfileira vários cortes na fila SQLite e dispara o worker em background."""
    safe_path = validate_input_path(req.video_path)
    if not req.items:
        raise HTTPException(status_code=400, detail="Nenhum corte informado para o lote.")

    fp_state = face_priority_store.get_state()
    eff_face_mode = req.face_priority_mode if req.face_priority_mode is not None else fp_state.get("mode", "off")
    job_ids: List[str] = []
    for idx, item in enumerate(req.items):
        params = {
            "video_path": str(safe_path),
            "inicio_s": item.inicio_s,
            "fim_s": item.fim_s,
            "layout": req.layout,
            "facecam_rect": req.facecam_rect,
            "gameplay_rect": req.gameplay_rect,
            "stacked_facecam_height": req.stacked_facecam_height,
            "aspect_ratio": req.aspect_ratio,
            "solo_align": req.solo_align,
            "face_priority_mode": eff_face_mode,
            "target_face_embedding": fp_state.get("target_embedding"),
            "subtitles": req.words,
            "subtitles_are_absolute": req.subtitles_are_absolute,
            "subtitle_preset": req.subtitle_preset,
            "burn_subtitles": req.burn_subtitles,
            "hook_title": item.hook_title or req.hook_title,
            "edited_clip_text": item.edited_clip_text,
            "progress_bar": req.progress_bar,
            "enhance_voice": req.enhance_voice,
            "normalize_audio": req.normalize_audio,
            "watermark_text": req.watermark_text,
            "dynamic_scene_switch": req.dynamic_scene_switch,
        }
        job = durable_queue.enqueue(
            org_id="org_default",
            job_type="render_clip",
            params=params,
            idempotency_key=f"batch_{int(time.time()*1000)}_{idx}_{item.inicio_s}_{item.fim_s}",
        )
        job_ids.append(job.job_id)

    batch_cancel = threading.Event()
    with _active_cancel_lock:
        _active_cancel_events.add(batch_cancel)

    def _run_batch(target_ids: List[str], ev: threading.Event):
        try:
            pipeline_runner.run_jobs(target_ids, cancel_event=ev)
        finally:
            with _active_cancel_lock:
                _active_cancel_events.discard(ev)

    background_tasks.add_task(_run_batch, list(job_ids), batch_cancel)
    return {"enqueued": len(job_ids), "job_ids": job_ids}


# Rotas da Central ao Vivo extraídas para fastclipper/api/routers/live.py


def _dir_size_mb(path: Path) -> float:
    if not path.exists():
        return 0.0
    total = 0
    for f in path.rglob("*"):
        if f.is_file():
            try:
                total += f.stat().st_size
            except OSError:
                pass
    return round(total / (1024 * 1024), 2)


@app.get("/api/v1/studio/storage", tags=["Studio"])
def studio_storage_stats():
    """Retorna uso de disco dos clipes gerados, exportações e buffers ao vivo."""
    return {
        "output_clips_mb": _dir_size_mb(CLIPS_ROOT),
        "exports_mb": _dir_size_mb(package_exporter.exports_root),
        "live_buffers_mb": _dir_size_mb(DATA_DIR / "projects" / "proj_default" / "live"),
    }


_active_cancel_lock = threading.Lock()
_active_cancel_events: set[threading.Event] = set()


@app.post("/api/v1/studio/cancel", tags=["Studio"])
def studio_cancel_active_render():
    """Solicita cancelamento imediato dos renders manuais ou lotes ativos (sem afetar a live)."""
    with _active_cancel_lock:
        for ev in list(_active_cancel_events):
            ev.set()
    return {"status": "cancelling", "cancelled": True}


@app.get("/api/v1/studio/batch-status", tags=["Studio"])
def studio_batch_status(ids: str = Query("")):
    """Consulta o estado consolidado de uma lista de job_ids separados por vírgula."""
    job_ids = [x.strip() for x in ids.split(",") if x.strip()]
    jobs = []
    done = 0
    failed = 0
    for jid in job_ids:
        job = durable_queue.get_job(jid)
        if not job:
            continue
        d = job.to_dict()
        jobs.append(d)
        if job.status in (JobStatus.APROVADO, JobStatus.PUBLICADO):
            done += 1
        elif job.status in (JobStatus.FALHOU, JobStatus.CANCELADO):
            failed += 1
    total = len(jobs)
    active = max(0, total - done - failed)
    return {
        "total": total,
        "done": done,
        "failed": failed,
        "active": active,
        "cancelled": any(j.get("status") == JobStatus.CANCELADO.value for j in jobs),
        "jobs": jobs,
    }


@app.post("/api/v1/studio/render-now", tags=["Studio"])
def render_studio_clip_immediate(req: StudioRenderRequest):
    """Renderiza um clipe imediatamente a partir dos parâmetros do Studio."""
    safe_path = validate_input_path(req.video_path)
    job_cancel = threading.Event()
    with _active_cancel_lock:
        _active_cancel_events.add(job_cancel)

    subtitles_payload = None
    subtitles_are_absolute = req.subtitles_are_absolute
    if req.words:
        subtitles_payload = req.words
    elif req.subtitle_text and req.subtitle_text.strip():
        palavras = req.subtitle_text.strip().split()
        if palavras:
            duracao = max(0.5, req.fim_s - req.inicio_s)
            passo = duracao / len(palavras)
            subtitles_payload = []
            for i, p in enumerate(palavras):
                # Tempos sempre relativos ao início do clipe cortado (0.0s)
                w_start = i * passo
                w_end = w_start + passo * 0.95
                subtitles_payload.append({
                    "word": p,
                    "start_s": round(w_start, 3),
                    "end_s": round(w_end, 3),
                })
            subtitles_are_absolute = False

    fp_state = face_priority_store.get_state()
    eff_face_mode = req.face_priority_mode if req.face_priority_mode is not None else fp_state.get("mode", "off")
    params = {
        "video_path": str(safe_path),
        "inicio_s": req.inicio_s,
        "fim_s": req.fim_s,
        "layout": req.layout,
        "facecam_rect": req.facecam_rect,
        "gameplay_rect": req.gameplay_rect,
        "stacked_facecam_height": req.stacked_facecam_height,
        "aspect_ratio": req.aspect_ratio,
        "solo_align": req.solo_align,
        "face_priority_mode": eff_face_mode,
        "target_face_embedding": fp_state.get("target_embedding"),
        "focus_center_x_ratio": req.focus_center_x_ratio,
        "subtitles": subtitles_payload,
        "subtitles_are_absolute": subtitles_are_absolute,
        "subtitle_preset": req.subtitle_preset,
        "burn_subtitles": req.burn_subtitles,
        "edited_clip_text": req.edited_clip_text,
        "hook_title": req.hook_title,
        "progress_bar": req.progress_bar,
        "enhance_voice": req.enhance_voice,
        "normalize_audio": req.normalize_audio,
        "watermark_text": req.watermark_text,
        "dynamic_scene_switch": req.dynamic_scene_switch,
    }

    try:
        result = pipeline_runner.render_clip(params, cancel_event=job_cancel)
    except InsufficientMemoryError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
    finally:
        with _active_cancel_lock:
            _active_cancel_events.discard(job_cancel)
    if not result.success:
        err = result.error or "Falha na renderização do clipe"
        if is_out_of_memory_error(err):
            raise HTTPException(status_code=503, detail=err)
        raise HTTPException(status_code=400, detail=err)

    filename = Path(result.output_video_path).name if result.output_video_path else None
    extra_outputs = [
        {
            **ex,
            "download_url": f"/api/v1/studio/video/{ex['filename']}",
        }
        for ex in (result.metadata or {}).get("extra_outputs", [])
        if ex.get("filename")
    ]
    return {
        "success": True,
        "filename": filename,
        "output_path": result.output_video_path,
        "duration": result.duration,
        "download_url": f"/api/v1/studio/video/{filename}" if filename else None,
        "extra_outputs": extra_outputs,
        "metadata": result.metadata,
    }


# -----------------------------------------------------------------------------
# Painel Web Operacional (Calm Premium Design System)
# -----------------------------------------------------------------------------

@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    return Response(status_code=204)


@app.get("/", response_class=HTMLResponse, tags=["Dashboard"])
def get_dashboard():
    studio_html = BUNDLE_ROOT / "fastclipper" / "web" / "studio.html"
    return HTMLResponse(content=studio_html.read_text(encoding="utf-8"), status_code=200)


# -----------------------------------------------------------------------------
# Singletons OBS WebSocket v5 & Chat ao Vivo + Montagem dos Routers de Domínio
# -----------------------------------------------------------------------------

from fastclipper.ingest.obs_websocket import ObsWebSocketClient  # noqa: E402
from fastclipper.live.chat_reader import LiveChatMonitor  # noqa: E402
from fastclipper.api.routers.control_plane import router as control_plane_router  # noqa: E402
from fastclipper.api.routers.export import router as export_router  # noqa: E402
from fastclipper.api.routers.live import router as live_router  # noqa: E402
from fastclipper.api.routers.obs_chat import router as obs_chat_router  # noqa: E402

obs_client = ObsWebSocketClient()
live_chat_monitor = LiveChatMonitor()
live_manager.obs_timeline = obs_client.timeline

app.include_router(control_plane_router)
app.include_router(live_router)
app.include_router(export_router)
app.include_router(obs_chat_router)
