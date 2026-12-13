"""Rotas de Exportação de Pacotes (.zip) e Métricas de Receita."""

from __future__ import annotations

from typing import Any, Dict, List, Literal, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from fastclipper.api.routers import get_app_module
from fastclipper.export.copy_generator import generate_post_copy

router = APIRouter(tags=["Exportação & Receita"])


class GenerateCopyRequest(BaseModel):
    transcript_text: str = ""
    platform: Literal["tiktok", "shorts", "reels", "youtube", "x"] = "tiktok"
    channel_name: Optional[str] = None
    use_llm: bool = False


class ExportPackageRequest(BaseModel):
    clip_filename: str
    platform: str = "tiktok"
    title: str = "Clipe Fast Clipper"
    description: str = ""
    hashtags: List[str] = []
    words: Optional[List[Dict[str, Any]]] = None
    cover_timestamp_s: float = 0.5
    inicio_s: float = 0.0
    fim_s: Optional[float] = None


class ClipResultRequest(BaseModel):
    clip_filename: str
    platform: str = "tiktok"
    post_url: Optional[str] = None
    views_24h: int = Field(0, ge=0)
    views_7d: int = Field(0, ge=0)
    revenue_brl: float = Field(0.0, ge=0.0)
    layout_mode: Optional[str] = None
    subtitle_preset: Optional[str] = None
    channel_id: Optional[str] = None
    notes: Optional[str] = None


@router.post("/api/v1/studio/generate-copy")
def studio_generate_copy(req: GenerateCopyRequest):
    """Gera título, descrição, gancho e hashtags por plataforma (offline ou LLM opcional)."""
    return generate_post_copy(
        transcript_text=req.transcript_text,
        platform=req.platform,
        channel_name=req.channel_name,
        use_llm=req.use_llm,
    )


@router.post("/api/v1/studio/export-package")
def studio_export_package(req: ExportPackageRequest):
    """Empacota MP4 + SRT + VTT + capa.jpg + texto pronto para postar em data/exports/."""
    _app = get_app_module()

    if not req.clip_filename or "/" in req.clip_filename or "\\" in req.clip_filename or ".." in req.clip_filename:
        raise HTTPException(status_code=403, detail="Nome de arquivo inválido.")
    out_dir = _app.pipeline_runner.output_dir.resolve()
    clip_path = (out_dir / req.clip_filename).resolve()
    if clip_path.parent != out_dir or not clip_path.is_file():
        raise HTTPException(status_code=404, detail="Clipe renderizado não encontrado.")

    return _app.package_exporter.export_package(
        clip_path=clip_path,
        platform=req.platform,
        title=req.title,
        description=req.description,
        hashtags=req.hashtags,
        words=req.words,
        cover_timestamp_s=req.cover_timestamp_s,
        inicio_s=req.inicio_s,
        fim_s=req.fim_s,
    )


@router.get("/api/v1/studio/export-zip/{day}/{zip_name}")
def studio_download_export_zip(day: str, zip_name: str):
    """Baixa o pacote completo (.zip) gerado em data/exports/."""
    _app = get_app_module()

    for part in (day, zip_name):
        if not part or "/" in part or "\\" in part or ".." in part:
            raise HTTPException(status_code=403, detail="Caminho de pacote inválido.")
    exports_root = _app.package_exporter.exports_root.resolve()
    target = (exports_root / day / zip_name).resolve()
    if target.parent.parent != exports_root or not target.is_file() or target.suffix.lower() != ".zip":
        raise HTTPException(status_code=404, detail="Pacote ZIP não encontrado.")
    return FileResponse(str(target), media_type="application/zip", filename=target.name)


@router.post("/api/v1/studio/results")
def studio_save_result(req: ClipResultRequest):
    """Registra views e receita de um clipe publicado no SQLite."""
    _app = get_app_module()

    return _app.sqlite_store.save_clip_result(
        clip_filename=req.clip_filename,
        platform=req.platform,
        post_url=req.post_url,
        views_24h=req.views_24h,
        views_7d=req.views_7d,
        revenue_brl=req.revenue_brl,
        layout_mode=req.layout_mode,
        subtitle_preset=req.subtitle_preset,
        channel_id=req.channel_id,
        notes=req.notes,
    )


@router.get("/api/v1/studio/results")
def studio_get_results():
    """Lista resultados registrados e resumo acumulado de views e receita."""
    _app = get_app_module()

    return {
        "results": _app.sqlite_store.list_clip_results(),
        "summary": _app.sqlite_store.get_results_summary(),
    }
