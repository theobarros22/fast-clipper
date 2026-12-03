"""
Ingestão de VODs locais e URLs autorizadas (yt-dlp) com registro obrigatório de autorização.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from fastclipper.ingest.precheck import MediaPrechecker
from fastclipper.live.youtube_live import SecuritySSRFError, YouTubeLiveIngestor
from fastclipper.storage.sqlite_store import SQLiteStore

logger = logging.getLogger(__name__)


def compute_file_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Calcula SHA-256 em streaming sem carregar o vídeo inteiro na memória."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        while True:
            chunk = f.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


class VodIngestor:
    """Importa arquivos locais ou baixa VODs autorizados via yt-dlp."""

    def __init__(
        self,
        store: SQLiteStore,
        projects_root: str | Path,
        prechecker: Optional[MediaPrechecker] = None,
    ):
        self.store = store
        self.projects_root = Path(projects_root)
        self.projects_root.mkdir(parents=True, exist_ok=True)
        self.prechecker = prechecker or MediaPrechecker(min_duration_s=1.0)
        self.store.ensure_default_project()

    def _validate_auth_ref(self, authorization_ref: str) -> str:
        ref = (authorization_ref or "").strip()
        if not ref:
            raise ValueError("Referência de autorização (authorization_ref) é obrigatória para qualquer fonte.")
        return ref

    def _validate_project_id(self, project_id: str) -> str:
        pid = (project_id or "").strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", pid):
            raise ValueError("project_id inválido: use apenas letras, números, '-' ou '_' (1 a 64 caracteres).")
        return pid

    def import_local_file(
        self,
        file_path: str | Path,
        authorization_ref: str,
        project_id: str = "proj_default",
        title: Optional[str] = None,
        copy_to_project: bool = False,
    ) -> Dict[str, Any]:
        """Valida e registra um arquivo de vídeo local no SQLite."""
        ref = self._validate_auth_ref(authorization_ref)
        project_id = self._validate_project_id(project_id)
        src = Path(file_path).resolve()
        if not src.is_file():
            raise FileNotFoundError(f"Arquivo de vídeo não encontrado: {src}")

        probe = self.prechecker.probe(src, require_audio=False)
        if not probe.is_valid:
            raise ValueError(f"Arquivo reprovado no pre-check: {probe.message}")

        target_path = src
        if copy_to_project:
            dest_dir = self.projects_root / project_id / "source"
            dest_dir.mkdir(parents=True, exist_ok=True)
            target_path = dest_dir / src.name
            if target_path.resolve() != src:
                shutil.copy2(src, target_path)

        sha256 = compute_file_sha256(target_path)
        return self.store.save_source(
            project_id=project_id,
            title=title or target_path.stem,
            origin_type="local_file",
            file_path=str(target_path),
            file_sha256=sha256,
            authorization_ref=ref,
            duration_s=probe.duration_s,
            width=probe.width,
            height=probe.height,
            has_audio=probe.has_audio,
        )

    def download_from_url(
        self,
        url: str,
        authorization_ref: str,
        project_id: str = "proj_default",
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Baixa um VOD autorizado via yt-dlp com proteção SSRF e salva no projeto."""
        ref = self._validate_auth_ref(authorization_ref)
        project_id = self._validate_project_id(project_id)
        dest_dir = (self.projects_root / project_id / "source").resolve()
        if not dest_dir.is_relative_to(self.projects_root.resolve()):
            raise ValueError("Caminho de projeto fora da pasta permitida.")
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Reaproveita o SSRF guard já validado
        YouTubeLiveIngestor(stream_url=url, buffer_dir=dest_dir)

        try:
            import yt_dlp
        except ImportError as exc:
            raise RuntimeError("yt-dlp não está instalado neste ambiente (.venv).") from exc

        ydl_opts = {
            "format": "bestvideo[ext=mp4]+bestaudio[ext=m4a]/best[ext=mp4]/best",
            "outtmpl": str(dest_dir / "%(id)s.%(ext)s"),
            "merge_output_format": "mp4",
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True)
            downloaded = Path(ydl.prepare_filename(info))
            if not downloaded.exists():
                downloaded = downloaded.with_suffix(".mp4")

        if not downloaded.is_file():
            raise RuntimeError("Download concluído, mas o arquivo MP4 final não foi localizado.")

        probe = self.prechecker.probe(downloaded, require_audio=False)
        if not probe.is_valid:
            raise ValueError(f"VOD baixado reprovado no pre-check: {probe.message}")

        from fastclipper.transcribe.youtube_captions import save_caption_meta, select_caption_track

        sha256 = compute_file_sha256(downloaded)
        track = select_caption_track(info or {}, (info or {}).get("language"))
        caption_url = track["url"] if track else None
        caption_lang = track["lang"] if track else (info or {}).get("language")
        caption_source = track["source"] if track else None
        save_caption_meta(
            downloaded.resolve(),
            origin_url=url,
            caption_url=caption_url,
            caption_lang=caption_lang,
            caption_source=caption_source,
        )

        saved = self.store.save_source(
            project_id=project_id,
            title=title or info.get("title") or downloaded.stem,
            origin_type="yt_dlp",
            origin_url=url,
            file_path=str(downloaded.resolve()),
            file_sha256=sha256,
            authorization_ref=ref,
            duration_s=probe.duration_s,
            width=probe.width,
            height=probe.height,
            has_audio=probe.has_audio,
        )
        saved["caption_url"] = caption_url
        saved["caption_lang"] = caption_lang
        return saved

    @staticmethod
    def _probe_audio_duration_s(file_path: Path, fallback_s: float = 0.0) -> float:
        """Obtém duração de arquivo somente-áudio via ffprobe (com fallback para metadado do yt-dlp)."""
        ffprobe = shutil.which("ffprobe") or "ffprobe"
        try:
            res = subprocess.run(
                [ffprobe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(file_path)],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if res.returncode == 0:
                dur = float((json.loads(res.stdout).get("format") or {}).get("duration") or 0.0)
                if dur > 0.0:
                    return round(dur, 3)
        except Exception:
            pass
        return round(max(0.0, float(fallback_s or 0.0)), 3)

    def download_audio_only(
        self,
        url: str,
        authorization_ref: str,
        project_id: str = "proj_default",
        title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Etapa 1 do download inteligente: baixa apenas a faixa de áudio (muito menor que o VOD completo)."""
        ref = self._validate_auth_ref(authorization_ref)
        project_id = self._validate_project_id(project_id)
        dest_dir = (self.projects_root / project_id / "source").resolve()
        if not dest_dir.is_relative_to(self.projects_root.resolve()):
            raise ValueError("Caminho de projeto fora da pasta permitida.")
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Proteção SSRF
        YouTubeLiveIngestor(stream_url=url, buffer_dir=dest_dir)

        try:
            import yt_dlp
        except ImportError as exc:
            raise RuntimeError("yt-dlp não está instalado neste ambiente (.venv).") from exc

        ydl_opts = {
            "format": "bestaudio[ext=m4a]/bestaudio/best",
            "outtmpl": str(dest_dir / "%(id)s_audio.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=True) or {}
            downloaded = Path(ydl.prepare_filename(info))
            if not downloaded.is_file():
                for ext in (".m4a", ".webm", ".opus", ".mp3", ".mp4"):
                    cand = downloaded.with_suffix(ext)
                    if cand.is_file():
                        downloaded = cand
                        break

        if not downloaded.is_file():
            raise RuntimeError("Download de áudio concluído, mas o arquivo final não foi localizado.")

        from fastclipper.transcribe.youtube_captions import save_caption_meta, select_caption_track

        sha256 = compute_file_sha256(downloaded)
        track = select_caption_track(info, info.get("language"))
        caption_url = track["url"] if track else None
        caption_lang = track["lang"] if track else info.get("language")
        save_caption_meta(
            downloaded.resolve(),
            origin_url=url,
            caption_url=caption_url,
            caption_lang=caption_lang,
            caption_source=track["source"] if track else None,
        )

        duration_s = self._probe_audio_duration_s(downloaded, fallback_s=float(info.get("duration") or 0.0))
        saved = self.store.save_source(
            project_id=project_id,
            title=title or info.get("title") or downloaded.stem,
            origin_type="yt_dlp_audio",
            origin_url=url,
            file_path=str(downloaded.resolve()),
            file_sha256=sha256,
            authorization_ref=ref,
            duration_s=duration_s,
            width=0,
            height=0,
            has_audio=True,
        )
        saved["audio_only"] = True
        saved["caption_url"] = caption_url
        saved["caption_lang"] = caption_lang
        return saved

    def download_ranges(
        self,
        url: str,
        ranges: Sequence[Tuple[float, float]],
        authorization_ref: str,
        project_id: str = "proj_default",
        title: Optional[str] = None,
        padding_s: float = 1.0,
    ) -> List[Dict[str, Any]]:
        """Etapa 2 do download inteligente: baixa em vídeo 1080p apenas os trechos escolhidos via download_ranges."""
        ref = self._validate_auth_ref(authorization_ref)
        project_id = self._validate_project_id(project_id)
        if not ranges:
            raise ValueError("Informe ao menos um intervalo (inicio_s, fim_s) para download.")

        pad = max(0.0, float(padding_s))
        validated: List[Tuple[float, float, float, float]] = []
        for idx, pair in enumerate(ranges):
            ini, fim = float(pair[0]), float(pair[1])
            if ini < 0.0 or fim <= ini:
                raise ValueError(f"Intervalo #{idx + 1} inválido: inicio_s={ini}, fim_s={fim}.")
            dl_ini = max(0.0, round(ini - pad, 3))
            dl_fim = round(fim + pad, 3)
            validated.append((ini, fim, dl_ini, dl_fim))

        dest_dir = (self.projects_root / project_id / "source").resolve()
        if not dest_dir.is_relative_to(self.projects_root.resolve()):
            raise ValueError("Caminho de projeto fora da pasta permitida.")
        dest_dir.mkdir(parents=True, exist_ok=True)

        # Proteção SSRF
        YouTubeLiveIngestor(stream_url=url, buffer_dir=dest_dir)

        try:
            import yt_dlp
            from yt_dlp.utils import download_range_func
        except ImportError as exc:
            raise RuntimeError("yt-dlp não está instalado neste ambiente (.venv).") from exc

        results: List[Dict[str, Any]] = []
        for idx, (req_ini, req_fim, dl_ini, dl_fim) in enumerate(validated, start=1):
            suffix = f"seg{idx}_{int(dl_ini)}_{int(dl_fim)}"
            ydl_opts = {
                "format": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/best[height<=1080][ext=mp4]/best",
                "outtmpl": str(dest_dir / f"%(id)s_{suffix}.%(ext)s"),
                "merge_output_format": "mp4",
                "download_ranges": download_range_func(None, [(dl_ini, dl_fim)]),
                "noplaylist": True,
                "quiet": True,
                "no_warnings": True,
            }
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True) or {}
                downloaded = Path(ydl.prepare_filename(info))
                if not downloaded.is_file():
                    downloaded = downloaded.with_suffix(".mp4")

            if not downloaded.is_file():
                raise RuntimeError(f"Trecho #{idx} ({dl_ini}s–{dl_fim}s) baixado, mas arquivo MP4 não localizado.")

            probe = self.prechecker.probe(downloaded, require_audio=False)
            if not probe.is_valid:
                raise ValueError(f"Trecho #{idx} reprovado no pre-check: {probe.message}")

            sha256 = compute_file_sha256(downloaded)
            base_title = title or info.get("title") or downloaded.stem
            saved = self.store.save_source(
                project_id=project_id,
                title=f"{base_title} [{int(req_ini)}s-{int(req_fim)}s]",
                origin_type="yt_dlp_range",
                origin_url=url,
                file_path=str(downloaded.resolve()),
                file_sha256=sha256,
                authorization_ref=ref,
                duration_s=probe.duration_s,
                width=probe.width,
                height=probe.height,
                has_audio=probe.has_audio,
            )
            saved["requested_start_s"] = req_ini
            saved["requested_end_s"] = req_fim
            saved["downloaded_start_s"] = dl_ini
            saved["downloaded_end_s"] = dl_fim
            results.append(saved)

        return results
