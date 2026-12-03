"""
Núcleo único de renderização FFmpeg 9:16 do Fast Clipper.

Centraliza a construção do grafo de filtros (Solo / Empilhado), queima de
legendas ASS em passo único e fallback automático de encoder de hardware para x264.
Utilizado tanto pelo IsolatedRenderAdapter quanto pelo PipelineRunner.
"""

from __future__ import annotations

import logging
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import List, Optional

from fastclipper.layouts.config import ChannelLayoutConfig, LayoutMode
from fastclipper.layouts.engine import LayoutEngine
from fastclipper.rendering.encoder import HardwareEncoderManager, SOFTWARE_ENCODER

logger = logging.getLogger(__name__)


def render_vertical_ffmpeg(
    output_path: Path,
    start_s: float,
    duration_s: float,
    ffmpeg_bin: str,
    ffprobe_bin: str,
    encoder_manager: HardwareEncoderManager,
    source_path: Optional[Path] = None,
    concat_file: Optional[Path] = None,
    layout_config: Optional[ChannelLayoutConfig] = None,
    ass_path: Optional[Path] = None,
    timeout_s: float = 600.0,
    cancel_event: Optional[threading.Event] = None,
    normalize_audio: bool = False,
    enhance_voice: bool = False,
    progress_bar: bool = False,
    watermark_text: Optional[str] = None,
    error_out: Optional[List[str]] = None,
    solo_align: str = "center",
    focus_center_x_ratio: Optional[float] = None,
    dynamic_scene_switch: bool = False,
    layout_segments: Optional[List[object]] = None,
    obs_timeline: Optional[object] = None,
    obs_clip_start_epoch_s: Optional[float] = None,
    obs_clip_end_epoch_s: Optional[float] = None,
) -> bool:
    """Executa um único passo FFmpeg para corte, layout 9:16 e queima opcional de legenda ASS."""
    if not source_path and not concat_file:
        raise ValueError("Informe source_path ou concat_file para renderização.")

    layout_engine = LayoutEngine(ffmpeg_bin=ffmpeg_bin, ffprobe_bin=ffprobe_bin)

    if source_path is not None:
        source_w, source_h = layout_engine.get_source_dimensions(source_path)
        input_args = ["-ss", str(start_s), "-t", str(duration_s), "-i", str(source_path)]
    else:
        assert concat_file is not None
        # Lê a primeira linha do concat para obter dimensões da origem
        first_line = next(
            (ln for ln in concat_file.read_text(encoding="utf-8").splitlines() if ln.startswith("file '")),
            "",
        )
        first_seg = Path(first_line.removeprefix("file '").removesuffix("'"))
        source_w, source_h = layout_engine.get_source_dimensions(first_seg)
        input_args = ["-f", "concat", "-safe", "0", "-i", str(concat_file), "-ss", str(start_s), "-t", str(duration_s)]

    cmd = [ffmpeg_bin, "-loglevel", "error", "-y"] + input_args

    target_w = layout_config.target_width if layout_config is not None else 1080
    target_h = layout_config.target_height if layout_config is not None else 1920

    if layout_config is not None:
        safety = layout_engine.validate_layout_safety(layout_config, source_w, source_h)
        if not safety.get("safe", True):
            msg = "; ".join(safety.get("errors", [])) or "Layout inválido fora dos limites do vídeo."
            logger.error("Layout reprovado antes do FFmpeg: %s", msg)
            if error_out is not None:
                error_out.append(msg)
            return False
        filtro_base = layout_engine.build_filter_graph(layout_config, source_w, source_h)
        eff_mode = layout_config.effective_mode()
        is_stacked = (
            eff_mode == LayoutMode.BLUR_FIT
            or (eff_mode == LayoutMode.STACKED and layout_config.facecam_rect is not None)
        )

        # Troca dinâmica de layout no meio do clipe via seam único (OBS WebSocket v5 -> fallback visual)
        resolved_segments = list(layout_segments) if layout_segments else []
        if (
            not resolved_segments
            and eff_mode == LayoutMode.STACKED
            and layout_config.facecam_rect is not None
            and (dynamic_scene_switch or obs_timeline is not None)
        ):
            try:
                from fastclipper.layouts.scene_detector import resolve_clip_layout_segments

                resolved_segments = resolve_clip_layout_segments(
                    video_path=source_path,
                    start_s=start_s,
                    duration_s=duration_s,
                    facecam_rect=layout_config.facecam_rect,
                    source_w=source_w,
                    source_h=source_h,
                    ffmpeg_bin=ffmpeg_bin,
                    dynamic_scene_switch=dynamic_scene_switch,
                    obs_timeline=obs_timeline,
                    obs_clip_start_epoch_s=obs_clip_start_epoch_s,
                    obs_clip_end_epoch_s=obs_clip_end_epoch_s,
                )
            except Exception as exc:
                logger.warning("Troca dinâmica de cena indisponível (%s); usando layout fixo.", exc)
                resolved_segments = []

        if resolved_segments and (
            len(resolved_segments) > 1
            or getattr(resolved_segments[0], "mode", None) != eff_mode
        ):
            filtro_base = layout_engine.build_segmented_filter_graph(
                layout_config, source_w, source_h, resolved_segments
            )
            is_stacked = True
        if (
            not is_stacked
            and layout_config.gameplay_rect is None
            and layout_config.target_height > layout_config.target_width
            and source_w > source_h
            and (solo_align in ("left", "right") or focus_center_x_ratio is not None)
        ):
            crop_w = max(2, int(round(source_h * layout_config.target_width / layout_config.target_height)))
            crop_w = min(source_w, crop_w - (crop_w % 2))
            max_x = max(0, source_w - crop_w)
            if focus_center_x_ratio is not None:
                center_px = source_w * max(0.0, min(1.0, float(focus_center_x_ratio)))
                crop_x = int(round(max(0.0, min(float(max_x), center_px - crop_w / 2.0))))
            else:
                crop_x = int(round(max_x * (0.22 if solo_align == "left" else 0.78)))
            filtro_base = (
                f"crop={crop_w}:{source_h}:{crop_x}:0,"
                f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,"
                f"crop={target_w}:{target_h}"
            )
    else:
        filtro_base = f"scale={target_w}:{target_h}:force_original_aspect_ratio=increase,crop={target_w}:{target_h}"
        is_stacked = False

    wm_clean = (watermark_text or "").strip()[:40]
    if wm_clean:
        safe_wm = (
            wm_clean.replace("\\", "\\\\")
            .replace(":", "\\:")
            .replace("'", "\\'")
            .replace("%", "\\%")
        )
        font_opt = ""
        for fp in (
            "C:/Windows/Fonts/segoeui.ttf",
            "C:/Windows/Fonts/arial.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ):
            if Path(fp).is_file():
                escaped_fp = fp.replace(":", "\\:")
                font_opt = f"fontfile='{escaped_fp}':"
                break
        wm_filter = (
            f"drawtext={font_opt}text='{safe_wm}':fontsize=28:fontcolor=white@0.75:"
            "shadowcolor=black@0.75:shadowx=2:shadowy=2:x=w-tw-28:y=28"
        )
        if is_stacked:
            filtro_base = filtro_base.replace("[outv]", "[pre_wm]") + f"; [pre_wm] {wm_filter} [outv]"
        else:
            filtro_base = f"{filtro_base},{wm_filter}"

    if progress_bar:
        bar_h = 10 if target_h >= target_w else 8
        dur_safe = max(0.5, float(duration_s))
        if not is_stacked:
            filtro_base = f"[0:v]{filtro_base}[outv]"
            is_stacked = True
        filtro_pb = filtro_base.replace("[outv]", "[pre_pb]")
        filtro_base = (
            f"{filtro_pb}; "
            f"[pre_pb]drawbox=x=0:y=ih-{bar_h}:w=iw:h={bar_h}:color=black@0.45:t=fill[pb_bg]; "
            f"color=c=#FACC15:s={target_w}x{bar_h}:d={dur_safe:.3f}[pb_fg]; "
            f"[pb_bg][pb_fg]overlay=x='-W+(W*t/{dur_safe:.3f})':y='H-{bar_h}':shortest=1[outv]"
        )

    cwd: Optional[str] = None
    if ass_path is not None and ass_path.is_file():
        # Usa cwd na pasta do .ass e nome relativo para evitar problemas com ':' no Windows
        cwd = str(ass_path.parent.resolve())
        ass_name = ass_path.name
        if is_stacked:
            filtro_mod = filtro_base.replace("[outv]", "[pre_sub]")
            filtro_final = f"{filtro_mod}; [pre_sub] ass={ass_name} [outv]"
            cmd.extend(["-filter_complex", filtro_final, "-map", "[outv]", "-map", "0:a?"])
        else:
            cmd.extend(["-vf", f"{filtro_base},ass={ass_name}"])
    else:
        if is_stacked:
            cmd.extend(["-filter_complex", filtro_base, "-map", "[outv]", "-map", "0:a?"])
        else:
            cmd.extend(["-vf", filtro_base])

    enc = encoder_manager.get_encoder()
    enc_args = encoder_manager.get_encoder_args(enc, width=target_w, height=target_h)
    af_chain: List[str] = []
    if enhance_voice:
        af_chain.append(
            "highpass=f=85,lowpass=f=14000,afftdn=nf=-25,"
            "equalizer=f=3000:t=q:w=1.2:g=2.5,"
            "acompressor=threshold=-18dB:ratio=3:attack=15:release=200:makeup=2"
        )
    if normalize_audio:
        af_chain.append("loudnorm=I=-14:TP=-1.5:LRA=11")
    audio_args = ["-af", ",".join(af_chain)] if af_chain else []
    resolved_out = output_path.resolve()
    full_cmd = list(cmd) + enc_args + audio_args + ["-c:a", "aac", "-b:a", "128k", str(resolved_out)]
    rc, stderr, cancelled = _run_ffmpeg_cancellable(
        full_cmd, cwd=cwd, timeout_s=timeout_s, cancel_event=cancel_event, output_path=resolved_out
    )
    if cancelled:
        return False

    if rc != 0 and enc != SOFTWARE_ENCODER:
        logger.warning("Hardware encoder '%s' falhou. Recorrendo ao %s.", enc, SOFTWARE_ENCODER)
        encoder_manager.mark_broken(enc)
        sw_args = encoder_manager.get_encoder_args(SOFTWARE_ENCODER, width=target_w, height=target_h)
        full_cmd = list(cmd) + sw_args + audio_args + ["-c:a", "aac", "-b:a", "128k", str(resolved_out)]
        rc, stderr, cancelled = _run_ffmpeg_cancellable(
            full_cmd, cwd=cwd, timeout_s=timeout_s, cancel_event=cancel_event, output_path=resolved_out
        )
        if cancelled:
            return False

    if rc != 0:
        logger.error("Erro no FFmpeg: %s", stderr)
        if error_out is not None:
            tail = " | ".join(ln.strip() for ln in (stderr or "").splitlines() if ln.strip())[-400:]
            if tail:
                error_out.append(tail)
        return False
    return True


def _run_ffmpeg_cancellable(
    cmd: List[str],
    cwd: Optional[str],
    timeout_s: float,
    cancel_event: Optional[threading.Event],
    output_path: Path,
) -> tuple[int, str, bool]:
    """Executa FFmpeg com suporte a cancelamento ativo e timeout sem travar pipe de stderr."""
    with tempfile.TemporaryFile(mode="w+t", encoding="utf-8", errors="replace") as stderr_file:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=subprocess.DEVNULL, stderr=stderr_file, text=True)
        deadline = time.monotonic() + max(1.0, float(timeout_s))

        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2.0)
                if output_path.exists():
                    try:
                        output_path.unlink()
                    except OSError:
                        pass
                logger.info("Renderização cancelada pelo usuário; processo FFmpeg encerrado.")
                return -1, "Cancelado pelo usuário.", True

            if time.monotonic() > deadline:
                proc.kill()
                proc.wait(timeout=2.0)
                logger.error("FFmpeg excedeu o tempo limite de %.0fs.", timeout_s)
                return -1, "Timeout na execução do FFmpeg.", False

            time.sleep(0.15)

        stderr_file.seek(0)
        stderr = stderr_file.read()
        return proc.returncode or 0, stderr or "", False
