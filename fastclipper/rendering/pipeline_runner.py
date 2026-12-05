"""
Executor contínuo de pipeline de renderização e processamento em background.

Conecta a Fila Durável (DurableTaskQueue) aos motores de mídia:
1. Validação estrita de integridade via MediaPrechecker (inspirado no AutoClip)
2. Enquadramento e composição vertical 9:16 (Solo / Stacked com proteção de Facecam e Gameplay)
3. Geração e queima de legendas animadas (ASS / SRT) com proteção anti-blink
4. Validação final via FFprobe e decodificação total do arquivo gerado
5. Atualização atômica de progresso, leasing e resultado do job na fila
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastclipper.ingest.buffer import SegmentedBuffer
from fastclipper.ingest.marker import CandidateClip, CandidateStatus
from fastclipper.ingest.precheck import MediaPrechecker
from fastclipper.layouts.config import ChannelLayoutConfig, LayoutMode, Rectangle
from fastclipper.layouts.engine import LayoutEngine
from fastclipper.multicreator.models import ComparisonMode, CreatorReactionTrack, CrossCreatorEvent
from fastclipper.multicreator.renderer import ComparisonRenderer
from fastclipper.process.memory_guard import (
    MINIMOS_GB,
    InsufficientMemoryError,
    ensure_free_memory,
    is_out_of_memory_error,
)
from fastclipper.queue.durable_queue import DurableTaskQueue, JobStatus, QueueJob
from fastclipper.rendering.adapter import IsolatedRenderAdapter, RenderResult
from fastclipper.rendering.encoder import HardwareEncoderManager, SOFTWARE_ENCODER
from fastclipper.rendering.render_core import render_vertical_ffmpeg
from fastclipper.subtitles.engine import SubtitleEngine
from fastclipper.subtitles.models import CaptionCue, CaptionPreset, WordTiming

logger = logging.getLogger(__name__)


@dataclass
class JobExecutionResult:
    job_id: str
    success: bool
    output_video_path: Optional[str] = None
    subtitles_path: Optional[str] = None
    duration: float = 0.0
    error: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


class PipelineRunner:
    """Worker de mídia autônomo que processa tarefas da fila durável."""

    def __init__(
        self,
        queue: Optional[DurableTaskQueue] = None,
        output_dir: Optional[str | Path] = None,
        worker_id: str = "worker-01",
        ffmpeg_bin: Optional[str] = None,
        ffprobe_bin: Optional[str] = None,
    ):
        self.queue = queue or DurableTaskQueue()
        self.output_dir = Path(output_dir or Path.cwd() / "data" / "output_clips")
        self.output_dir.mkdir(parents=True, exist_ok=True)
        self.worker_id = worker_id

        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
        self.ffprobe_bin = ffprobe_bin or shutil.which("ffprobe") or "ffprobe"

        self.prechecker = MediaPrechecker(ffprobe_bin=self.ffprobe_bin, min_duration_s=1.0)
        self.render_adapter = IsolatedRenderAdapter(
            output_dir=self.output_dir,
            ffmpeg_bin=self.ffmpeg_bin,
            ffprobe_bin=self.ffprobe_bin,
        )
        self.subtitle_engine = SubtitleEngine()
        self.comparison_renderer = ComparisonRenderer(
            output_dir=self.output_dir,
            ffmpeg_bin=self.ffmpeg_bin,
            ffprobe_bin=self.ffprobe_bin,
        )
        self.encoder_manager = HardwareEncoderManager(ffmpeg_bin=self.ffmpeg_bin)
        self._cancel_event = threading.Event()

    def set_output_dir(self, novo: str | Path) -> Path:
        """Aponta o runner e seus renderizadores para outra pasta de saída (uma por tarefa)."""
        pasta = Path(novo)
        pasta.mkdir(parents=True, exist_ok=True)
        self.output_dir = pasta
        self.render_adapter.output_dir = pasta
        self.comparison_renderer.output_dir = pasta
        return pasta

    def request_cancel(self) -> None:
        """Sinaliza cancelamento imediato da renderização e do lote atual."""
        self._cancel_event.set()

    def clear_cancel(self) -> None:
        """Limpa o sinal de cancelamento antes de iniciar novo processamento."""
        self._cancel_event.clear()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def render_clip(
        self,
        params: Dict[str, Any],
        job_id: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> JobExecutionResult:
        """Executa a cadeia de renderização de um clipe (9:16, 16:9 ou ambos) a partir de um vídeo fonte."""
        job_id = job_id or f"clip_{uuid.uuid4().hex[:8]}"
        t0 = time.time()

        aspect_ratio = str(params.get("aspect_ratio", "9:16")).strip().lower()
        if aspect_ratio in ("both", "ambos"):
            res_v = self.render_clip({**params, "aspect_ratio": "9:16"}, job_id=job_id, cancel_event=cancel_event)
            if not res_v.success:
                return res_v
            res_h = self.render_clip(
                {**params, "aspect_ratio": "16:9", "output_filename": f"{job_id}_16x9.mp4"},
                job_id=f"{job_id}_16x9",
                cancel_event=cancel_event,
            )
            if not res_h.success:
                return res_h
            extra = list(res_v.metadata.get("extra_outputs", []))
            if res_h.output_video_path:
                extra.append({
                    "aspect_ratio": "16:9",
                    "filename": Path(res_h.output_video_path).name,
                    "output_path": res_h.output_video_path,
                })
            res_v.metadata["extra_outputs"] = extra
            res_v.metadata["aspect_ratio"] = "both"
            return res_v

        video_path_str = params.get("video_path")
        if not video_path_str:
            return JobExecutionResult(
                job_id=job_id,
                success=False,
                error="Parâmetro obrigatório 'video_path' ausente.",
            )

        video_path = Path(video_path_str).resolve()
        inicio_s = float(params.get("inicio_s", 0.0))
        fim_s = float(params.get("fim_s", 0.0))
        duracao_planejada = fim_s - inicio_s

        if duracao_planejada <= 0:
            return JobExecutionResult(
                job_id=job_id,
                success=False,
                error=f"Duração inválida do corte: início={inicio_s}s, fim={fim_s}s.",
            )

        # 1. Media Pre-Check (validação antecipada, aceita vídeos sem áudio por padrão)
        explicit_require_audio = params.get("require_audio")
        precheck_res = self.prechecker.probe(
            video_path,
            require_audio=bool(explicit_require_audio) if explicit_require_audio is not None else False,
        )
        if not precheck_res.is_valid:
            return JobExecutionResult(
                job_id=job_id,
                success=False,
                error=f"Mídia de origem reprovada no pré-check: {precheck_res.message}",
                metadata={"precheck": precheck_res.to_dict()},
            )

        if precheck_res.duration_s and fim_s > precheck_res.duration_s:
            fim_s = float(precheck_res.duration_s)
            duracao_planejada = fim_s - inicio_s
            if duracao_planejada <= 0:
                return JobExecutionResult(
                    job_id=job_id,
                    success=False,
                    error=f"Corte fora da duração da origem ({precheck_res.duration_s:.2f}s).",
                )

        require_audio = bool(explicit_require_audio) if explicit_require_audio is not None else bool(precheck_res.has_audio)

        # 2. Configuração de Layout (9:16 Solo/Empilhado ou 16:9 Horizontal)
        is_16x9 = aspect_ratio == "16:9"
        target_w, target_h = (1920, 1080) if is_16x9 else (1080, 1920)
        layout_mode_str = params.get("layout_mode", params.get("layout", "solo")).lower()
        if is_16x9:
            mode = LayoutMode.SOLO
        elif layout_mode_str == "stacked":
            mode = LayoutMode.STACKED
        elif layout_mode_str == "blur_fit":
            mode = LayoutMode.BLUR_FIT
        else:
            mode = LayoutMode.SOLO

        fc_rect = None
        if not is_16x9 and "facecam_rect" in params and params["facecam_rect"]:
            r = params["facecam_rect"]
            fc_rect = Rectangle(int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"]))

        gp_rect = None
        if not is_16x9 and "gameplay_rect" in params and params["gameplay_rect"]:
            r = params["gameplay_rect"]
            gp_rect = Rectangle(int(r["x"]), int(r["y"]), int(r["w"]), int(r["h"]))

        # 2.1 Reconhecimento Facial & Priorização Automática de Destaque (quando ativo em 9:16)
        face_priority_mode = str(params.get("face_priority_mode") or "off").strip().lower()
        target_face_embedding = params.get("target_face_embedding")
        focus_center_x_ratio: Optional[float] = (
            float(params["focus_center_x_ratio"])
            if params.get("focus_center_x_ratio") is not None
            else None
        )
        face_focus_meta: Optional[Dict[str, Any]] = None
        effective_solo_align = str(params.get("solo_align", "center") or "center")

        if not is_16x9 and face_priority_mode in ("auto_speaker", "target_face", "largest_face"):
            try:
                from fastclipper.layouts.facecam_detector import FacecamDetector

                focus_res = FacecamDetector().resolve_clip_focus(
                    video_path=video_path,
                    inicio_s=inicio_s,
                    fim_s=fim_s,
                    priority_mode=face_priority_mode,
                    target_embedding=target_face_embedding,
                )
                face_focus_meta = focus_res
                if focus_res.get("detected"):
                    if focus_center_x_ratio is None and focus_res.get("focus_center_x_ratio") is not None:
                        focus_center_x_ratio = float(focus_res["focus_center_x_ratio"])
                    if focus_res.get("solo_align"):
                        effective_solo_align = str(focus_res["solo_align"])
                    if mode == LayoutMode.STACKED and fc_rect is None and focus_res.get("facecam_rect"):
                        fr = focus_res["facecam_rect"]
                        fc_rect = Rectangle(int(fr["x"]), int(fr["y"]), int(fr["w"]), int(fr["h"]))
            except Exception as exc:
                logger.warning("Falha na resolução de foco facial automático: %s", exc)

        layout_config = ChannelLayoutConfig(
            channel_id=params.get("channel_id", "default_channel"),
            mode=mode,
            facecam_rect=fc_rect,
            gameplay_rect=gp_rect,
            stacked_facecam_height=int(params.get("stacked_facecam_height", 720)),
            target_width=target_w,
            target_height=target_h,
        )

        # 3. Geração de Legendas (.ass) e Tarja de Título/Gancho opcional
        subtitles_data = params.get("subtitles")
        subtitles_are_absolute = bool(params.get("subtitles_are_absolute", False))
        edited_clip_text = (str(params.get("edited_clip_text") or "")).strip()
        hook_title = (str(params.get("hook_title") or "")).strip()[:140] or None
        burn_subs_requested = bool(params.get("burn_subtitles", True))
        ass_path: Optional[Path] = None
        cues: List[CaptionCue] = []

        if (
            edited_clip_text
            and isinstance(subtitles_data, list)
            and subtitles_data
            and all(isinstance(item, dict) and "word" in item for item in subtitles_data)
        ):
            orig_wt = [
                WordTiming(
                    word=str(item.get("word", "")),
                    start_s=float(item.get("start_s", 0.0)),
                    end_s=float(item.get("end_s", 0.0)),
                )
                for item in subtitles_data
            ]
            realigned_wt = self.subtitle_engine.realign_edited_words(
                orig_wt,
                edited_text=edited_clip_text,
                clip_start_s=inicio_s if subtitles_are_absolute else 0.0,
                clip_end_s=fim_s if subtitles_are_absolute else duracao_planejada,
            )
            subtitles_data = [{"word": w.word, "start_s": w.start_s, "end_s": w.end_s} for w in realigned_wt]

        if subtitles_data:
            cues = self._parse_subtitles_data(
                subtitles_data,
                inicio_s=inicio_s,
                duracao_s=duracao_planejada,
                subtitles_are_absolute=subtitles_are_absolute,
            )

        if cues or hook_title:
            preset_name = params.get("subtitle_preset", "viral_bounce")
            try:
                preset = CaptionPreset(preset_name)
            except ValueError:
                preset = CaptionPreset.VIRAL_BOUNCE

            cues_to_write = cues if (burn_subs_requested or not hook_title) else []
            ass_content = self.subtitle_engine.generate_ass(
                cues_to_write,
                preset=preset,
                play_res_x=target_w,
                play_res_y=target_h,
                hook_title=hook_title,
                clip_duration_s=duracao_planejada,
            )
            ass_path = self.output_dir / f"{job_id}_subs.ass"
            ass_path.write_text(ass_content, encoding="utf-8")

        # 4. Renderização e Queima de Legenda / Tarja / Retenção
        try:
            ensure_free_memory(MINIMOS_GB["render"], "render")
        except InsufficientMemoryError:
            if ass_path is not None:
                ass_path.unlink(missing_ok=True)
            raise

        burn_subtitles = bool(ass_path and (hook_title or (burn_subs_requested and bool(cues))))
        suffix = "_16x9.mp4" if is_16x9 else "_9x16.mp4"
        output_filename = params.get("output_filename") or f"{job_id}{suffix}"
        caminho_saida = self.output_dir / output_filename

        ffmpeg_errors: List[str] = []
        render_ok = self._render_ffmpeg_direct(
            source_path=video_path,
            start_s=inicio_s,
            duration_s=duracao_planejada,
            output_path=caminho_saida,
            layout_config=layout_config,
            ass_path=ass_path if burn_subtitles else None,
            normalize_audio=bool(params.get("normalize_audio", False)),
            enhance_voice=bool(params.get("enhance_voice", False)),
            progress_bar=bool(params.get("progress_bar", False)),
            watermark_text=params.get("watermark_text"),
            cancel_event=cancel_event,
            error_out=ffmpeg_errors,
            solo_align=effective_solo_align,
            focus_center_x_ratio=focus_center_x_ratio,
            dynamic_scene_switch=bool(params.get("dynamic_scene_switch", False)),
            layout_segments=params.get("layout_segments"),
            obs_timeline=params.get("obs_timeline"),
            obs_clip_start_epoch_s=params.get("obs_clip_start_epoch_s"),
            obs_clip_end_epoch_s=params.get("obs_clip_end_epoch_s"),
        )

        if not render_ok or not caminho_saida.exists():
            caminho_saida.unlink(missing_ok=True)
            if ass_path is not None:
                ass_path.unlink(missing_ok=True)
            detail = ffmpeg_errors[-1] if ffmpeg_errors else "Falha na execução do pipeline FFmpeg de renderização."
            return JobExecutionResult(
                job_id=job_id,
                success=False,
                error=detail,
            )

        # 5. Validação Estrita do Clipe Renderizado com FFprobe
        validacao = self.render_adapter.validate_media_ffprobe(
            caminho_arquivo=caminho_saida,
            duracao_esperada=duracao_planejada,
            largura_esperada=target_w,
            altura_esperada=target_h,
            require_audio=require_audio,
        )

        if not validacao["valid"]:
            caminho_saida.unlink(missing_ok=True)
            if ass_path is not None:
                ass_path.unlink(missing_ok=True)
            return JobExecutionResult(
                job_id=job_id,
                success=False,
                output_video_path=None,
                error=f"Clipe gerado falhou na validação estrita do FFprobe: {validacao['errors']}",
                metadata={"ffprobe_errors": validacao["errors"]},
            )

        tempo_total = round(time.time() - t0, 3)

        return JobExecutionResult(
            job_id=job_id,
            success=True,
            output_video_path=str(caminho_saida),
            subtitles_path=str(ass_path) if ass_path else None,
            duration=validacao["duration"],
            metadata={
                "render_time_s": tempo_total,
                "layout": mode.value,
                "subtitles_burned": burn_subtitles,
                "file_size_bytes": caminho_saida.stat().st_size,
                "face_focus": face_focus_meta,
            },
        )

    def process_job(
        self,
        job: QueueJob,
        cancel_event: Optional[threading.Event] = None,
    ) -> JobExecutionResult:
        """Executa um trabalho assumido da fila atualizando progresso e estados."""
        logger.info("Worker %s iniciando job %s (%s)", self.worker_id, job.job_id, job.job_type)

        try:
            if job.job_type == "render_clip":
                self.queue.update_progress(
                    job_id=job.job_id,
                    worker_id=self.worker_id,
                    progress_percent=15.0,
                    step_description="Validando mídia e parâmetros",
                )

                result = self.render_clip(job.params, job_id=job.job_id, cancel_event=cancel_event)

                if cancel_event is not None and cancel_event.is_set() and not result.success:
                    self.queue.cancel_job(job.job_id, "Cancelado pelo usuário")
                    return result

                if result.success:
                    self.queue.complete_job(
                        job_id=job.job_id,
                        worker_id=self.worker_id,
                        result=result.to_dict(),
                        final_status=JobStatus.APROVADO,
                    )
                    logger.info("Job %s concluído com sucesso em %s", job.job_id, result.output_video_path)
                else:
                    err_msg = result.error or "Erro desconhecido na renderização"
                    is_oom = is_out_of_memory_error(err_msg)
                    if is_oom and not err_msg.startswith("Sem memória:"):
                        err_msg = f"Sem memória: {err_msg}"
                    self.queue.fail_job(
                        job_id=job.job_id,
                        worker_id=self.worker_id,
                        error_message=err_msg,
                        retryable=not is_oom,
                    )
                    logger.warning("Job %s falhou: %s", job.job_id, err_msg)

                return result

            elif job.job_type == "render_comparison":
                self.queue.update_progress(
                    job_id=job.job_id,
                    worker_id=self.worker_id,
                    progress_percent=20.0,
                    step_description="Sincronizando faixas de criadores",
                )
                result = self._process_comparison_job(job)
                return result

            else:
                msg = f"Tipo de trabalho não suportado: {job.job_type}"
                self.queue.fail_job(job_id=job.job_id, worker_id=self.worker_id, error_message=msg)
                return JobExecutionResult(job_id=job.job_id, success=False, error=msg)

        except InsufficientMemoryError as exc:
            msg = f"Sem memória: {exc}"
            logger.warning("Job %s falhou por falta de memória: %s", job.job_id, msg)
            self.queue.fail_job(
                job_id=job.job_id,
                worker_id=self.worker_id,
                error_message=msg,
                retryable=False,
            )
            return JobExecutionResult(job_id=job.job_id, success=False, error=msg)
        except Exception as e:
            logger.exception("Exceção não tratada durante o processamento do job %s", job.job_id)
            msg = str(e)
            is_oom = is_out_of_memory_error(msg)
            if is_oom and not msg.startswith("Sem memória:"):
                msg = f"Sem memória: {msg}"
            self.queue.fail_job(
                job_id=job.job_id,
                worker_id=self.worker_id,
                error_message=msg,
                retryable=not is_oom,
            )
            return JobExecutionResult(job_id=job.job_id, success=False, error=msg)

    def run_single_step(self, job_types: Optional[List[str]] = None) -> Optional[JobExecutionResult]:
        """Tenta assumir e processar um único trabalho da fila."""
        job = self.queue.lease_next_job(worker_id=self.worker_id, job_types=job_types)
        if not job:
            return None
        return self.process_job(job)

    def run_worker_loop(
        self,
        max_jobs: Optional[int] = None,
        poll_interval_s: float = 0.5,
        stop_event: Optional[threading.Event] = None,
    ) -> List[JobExecutionResult]:
        """Loop contínuo de consumo da fila com controle de término."""
        results: List[JobExecutionResult] = []
        jobs_processed = 0

        while True:
            if stop_event and stop_event.is_set():
                break

            if max_jobs is not None and jobs_processed >= max_jobs:
                break

            res = self.run_single_step()
            if res:
                results.append(res)
                jobs_processed += 1
            else:
                time.sleep(poll_interval_s)

        return results

    # -------------------------------------------------------------------------
    # Métodos Auxiliares Internos
    # -------------------------------------------------------------------------

    def run_jobs(
        self,
        job_ids: List[str],
        cancel_event: Optional[threading.Event] = None,
    ) -> List[JobExecutionResult]:
        """Executa exclusivamente os job_ids informados, marcando restantes como cancelados se interrompido."""
        results: List[JobExecutionResult] = []
        for idx, jid in enumerate(job_ids):
            if cancel_event is not None and cancel_event.is_set():
                for rem_id in job_ids[idx:]:
                    self.queue.cancel_job(rem_id, "Cancelado pelo usuário")
                break
            job = self.queue.lease_job(jid, self.worker_id)
            if job is not None:
                results.append(self.process_job(job, cancel_event=cancel_event))
        return results

    def _render_ffmpeg_direct(
        self,
        source_path: Path,
        start_s: float,
        duration_s: float,
        output_path: Path,
        layout_config: ChannelLayoutConfig,
        ass_path: Optional[Path] = None,
        normalize_audio: bool = False,
        enhance_voice: bool = False,
        progress_bar: bool = False,
        watermark_text: Optional[str] = None,
        cancel_event: Optional[threading.Event] = None,
        error_out: Optional[List[str]] = None,
        solo_align: str = "center",
        focus_center_x_ratio: Optional[float] = None,
        dynamic_scene_switch: bool = False,
        layout_segments: Optional[List[Any]] = None,
        obs_timeline: Optional[Any] = None,
        obs_clip_start_epoch_s: Optional[float] = None,
        obs_clip_end_epoch_s: Optional[float] = None,
    ) -> bool:
        """Renderiza via núcleo unificado render_core com suporte a layout 9:16 e legenda ASS."""
        return render_vertical_ffmpeg(
            output_path=output_path,
            start_s=start_s,
            duration_s=duration_s,
            ffmpeg_bin=self.ffmpeg_bin,
            ffprobe_bin=self.ffprobe_bin,
            encoder_manager=self.encoder_manager,
            source_path=source_path,
            layout_config=layout_config,
            ass_path=ass_path,
            cancel_event=cancel_event,
            normalize_audio=normalize_audio,
            enhance_voice=enhance_voice,
            progress_bar=progress_bar,
            watermark_text=watermark_text,
            error_out=error_out,
            solo_align=solo_align,
            focus_center_x_ratio=focus_center_x_ratio,
            dynamic_scene_switch=dynamic_scene_switch,
            layout_segments=layout_segments,
            obs_timeline=obs_timeline,
            obs_clip_start_epoch_s=obs_clip_start_epoch_s,
            obs_clip_end_epoch_s=obs_clip_end_epoch_s,
        )

    def _parse_subtitles_data(
        self,
        data: Any,
        inicio_s: float = 0.0,
        duracao_s: float = 0.0,
        subtitles_are_absolute: bool = False,
    ) -> List[CaptionCue]:
        """Converte dados brutos de legendas em CaptionCue válidos e relativos ao início do clipe (0s)."""
        if not data:
            return []

        cues: List[CaptionCue] = []

        # Se já for lista de CaptionCue
        if isinstance(data, list) and len(data) > 0 and isinstance(data[0], CaptionCue):
            cues = list(data)
        elif isinstance(data, list):
            # Caso 1: lista de palavras individuais {"word": "...", "start_s": ..., "end_s": ...}
            if all("word" in item for item in data if isinstance(item, dict)):
                words = [
                    WordTiming(
                        word=str(item.get("word", "")),
                        start_s=float(item.get("start_s", 0.0)),
                        end_s=float(item.get("end_s", 0.0)),
                    )
                    for item in data
                ]
                cues = self.subtitle_engine.chunk_words(words)
            else:
                # Caso 2: lista de cues estruturadas {"start_s": ..., "end_s": ..., "text": ...}
                for idx, item in enumerate(data):
                    if isinstance(item, dict):
                        cues.append(
                            CaptionCue(
                                cue_id=item.get("cue_id", f"cue_{idx:04d}"),
                                start_s=float(item.get("start_s", 0.0)),
                                end_s=float(item.get("end_s", 0.0)),
                                text=str(item.get("text", "")),
                            )
                        )

        return self._normalize_cues_to_clip(
            cues=cues,
            inicio_s=inicio_s,
            duracao_s=duracao_s,
            subtitles_are_absolute=subtitles_are_absolute,
        )

    def _normalize_cues_to_clip(
        self,
        cues: List[CaptionCue],
        inicio_s: float,
        duracao_s: float,
        subtitles_are_absolute: bool = False,
    ) -> List[CaptionCue]:
        """Garante que os timestamps das legendas sejam relativos ao início do clipe (0.0s)."""
        if not cues or inicio_s <= 0.0:
            return cues

        min_start = min(c.start_s for c in cues)
        should_shift = subtitles_are_absolute or (min_start >= inicio_s)
        if not should_shift:
            return cues

        normalized: List[CaptionCue] = []
        for cue in cues:
            rel_start = cue.start_s - inicio_s
            rel_end = cue.end_s - inicio_s
            if rel_end <= 0.0 or (duracao_s > 0.0 and rel_start >= duracao_s):
                continue

            clamped_start = max(0.0, rel_start)
            clamped_end = min(duracao_s, rel_end) if duracao_s > 0.0 else rel_end
            if clamped_end <= clamped_start:
                continue

            rel_words: List[WordTiming] = []
            for w in cue.words:
                w_start = max(0.0, w.start_s - inicio_s)
                w_end = min(duracao_s, w.end_s - inicio_s) if duracao_s > 0.0 else (w.end_s - inicio_s)
                if w_end > w_start:
                    rel_words.append(WordTiming(word=w.word, start_s=round(w_start, 3), end_s=round(w_end, 3)))

            normalized.append(
                CaptionCue(
                    cue_id=cue.cue_id,
                    start_s=round(clamped_start, 3),
                    end_s=round(clamped_end, 3),
                    text=cue.text,
                    words=rel_words,
                )
            )
        return normalized

    def _process_comparison_job(self, job: QueueJob) -> JobExecutionResult:
        """Processa trabalho de comparação Cross-POV multi-criador."""
        p = job.params
        event_id = p.get("event_id", f"evt_{uuid.uuid4().hex[:6]}")
        mode_str = p.get("mode", "split").lower()
        mode = ComparisonMode.SPLIT_VERTICAL if mode_str == "split" else ComparisonMode.SEQUENTIAL

        tracks: List[CreatorReactionTrack] = []
        for idx, t in enumerate(p.get("tracks", []), 1):
            tracks.append(
                CreatorReactionTrack(
                    track_id=t.get("track_id", f"track_{idx}"),
                    event_id=event_id,
                    creator_name=t["creator_name"],
                    video_path=t["video_path"],
                    stream_offset_s=float(t.get("offset", 0.0)),
                    start_s=float(t.get("start_s", p.get("start_s", 0.0))),
                    end_s=float(t.get("end_s", p.get("end_s", 2.0))),
                    has_authorization=bool(t.get("authorized", True)),
                    authorization_ref=t.get("auth_ref", "AUTH-DEFAULT-2026"),
                    has_spoiler=bool(t.get("spoiler", False)),
                    order=idx,
                )
            )

        event = CrossCreatorEvent(
            event_id=event_id,
            title=p.get("title", f"Evento {event_id}"),
            description=p.get("description", "Comparação de reação multi-criador"),
            tracks=tracks,
        )

        ensure_free_memory(MINIMOS_GB["render"], "render")
        res = self.comparison_renderer.render_event_comparison(
            event=event,
            mode=mode,
            output_filename=p.get("output_filename"),
        )

        is_ok = bool(res.get("ok") or res.get("success"))
        if is_ok:
            self.queue.complete_job(
                job_id=job.job_id,
                worker_id=self.worker_id,
                result=res,
                final_status=JobStatus.APROVADO,
            )
            return JobExecutionResult(
                job_id=job.job_id,
                success=True,
                output_video_path=res.get("output_path"),
                duration=res.get("duration", 0.0),
                metadata=res,
            )
        else:
            err_msg = str(res.get("errors") or res.get("error") or "Falha na comparação")
            is_oom = is_out_of_memory_error(err_msg)
            if is_oom and not err_msg.startswith("Sem memória:"):
                err_msg = f"Sem memória: {err_msg}"
            self.queue.fail_job(
                job_id=job.job_id,
                worker_id=self.worker_id,
                error_message=err_msg,
                retryable=not is_oom,
            )
            return JobExecutionResult(
                job_id=job.job_id,
                success=False,
                error=err_msg,
                metadata=res,
            )
