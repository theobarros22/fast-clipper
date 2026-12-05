"""
Gerenciador de captura e clipping ao vivo (YouTube Live e X/Twitter Live).

Conecta a ingestão contínua em segmentos MPEG-TS (via yt-dlp + FFmpeg) ao
SegmentedBuffer e ao ManualMarker, permitindo cortes instantâneos ou com janela
posterior e auto-clipping por picos de áudio enquanto a live acontece.
"""

from __future__ import annotations

import ipaddress
import logging
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastclipper.ingest.buffer import SegmentedBuffer
from fastclipper.ingest.clock import VirtualClock
from fastclipper.ingest.marker import CandidateStatus, ManualMarker
from fastclipper.live.screen_capture import (
    ScreenSpec,
    build_capture_command,
    is_screen_url,
    parse_screen_url,
    resolve_backend,
)
from fastclipper.live.youtube_live import SecuritySSRFError, YouTubeLiveIngestor

logger = logging.getLogger(__name__)


def _validate_public_http_url(url: str) -> None:
    """Garante que uma URL resolvida (ex.: CDN HLS) seja HTTP/HTTPS pública (anti-SSRF)."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise SecuritySSRFError(f"Esquema inválido na URL de stream: {parsed.scheme}")
    hostname = (parsed.hostname or "").lower()
    if not hostname or hostname in ("localhost", "127.0.0.1", "::1", "0.0.0.0"):
        raise SecuritySSRFError(f"Host interno bloqueado na URL de stream: {hostname}")
    try:
        ip = ipaddress.ip_address(hostname)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise SecuritySSRFError(f"IP não público bloqueado na URL de stream: {ip}")
    except ValueError:
        pass


def _build_yt_dlp_js_runtimes() -> Dict[str, Any]:
    runtimes: Dict[str, Any] = {}
    if shutil.which("deno"):
        runtimes["deno"] = {}
    if shutil.which("node"):
        runtimes["node"] = {}
    return runtimes


def resolve_live_stream_url(page_url: str) -> str:
    """Resolve a URL de mídia (HLS/manifest) de uma live pública via yt-dlp."""
    fmt_selector = (
        "best[vcodec^=avc1][ext=mp4]/best[ext=mp4]/best/"
        "bestvideo[vcodec^=avc1]+bestaudio/bestvideo+bestaudio/bestvideo"
    )
    try:
        import yt_dlp  # type: ignore

        ydl_opts: Dict[str, Any] = {
            "format": fmt_selector,
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
        }
        js_rt = _build_yt_dlp_js_runtimes()
        if js_rt:
            ydl_opts["js_runtimes"] = js_rt
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(page_url, download=False)
            if not info:
                raise RuntimeError("Não foi possível extrair informações da transmissão.")
            stream_url = info.get("url")
            if stream_url:
                _validate_public_http_url(stream_url)
                return stream_url
            req_fmts = info.get("requested_formats") or []
            urls = [f.get("url") for f in req_fmts if isinstance(f, dict) and f.get("url")]
            if urls:
                for u in urls[:2]:
                    _validate_public_http_url(u)
                return "\n".join(urls[:2])
            raise RuntimeError("URL de stream ao vivo não encontrada para este link.")
    except ImportError:
        yt_dlp_bin = shutil.which("yt-dlp")
        if not yt_dlp_bin:
            raise RuntimeError("yt-dlp não encontrado no ambiente (.venv nem PATH).")
        proc = subprocess.run(
            [
                yt_dlp_bin,
                "-g",
                "--no-playlist",
                "--no-warnings",
                "-f",
                fmt_selector,
                page_url,
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            raise RuntimeError(f"Falha ao resolver stream ao vivo via yt-dlp: {err}")
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if not lines:
            raise RuntimeError("yt-dlp não retornou URL de stream para esta live.")
        for u in lines[:2]:
            _validate_public_http_url(u)
        return "\n".join(lines[:2])


def _measure_segment_volume_db(ffmpeg_bin: str, seg_path: Path) -> Optional[float]:
    """Mede o volume máximo (dB) de um segmento para detecção simples de pico ao vivo."""
    try:
        proc = subprocess.run(
            [ffmpeg_bin, "-hide_banner", "-i", str(seg_path), "-af", "volumedetect", "-f", "null", "-"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        match = re.search(r"max_volume:\s*(-?\d+(?:\.\d+)?)\s*dB", proc.stderr or "")
        if match:
            return float(match.group(1))
    except Exception:
        pass
    return None


class LiveClipSession:
    """Sessão ativa de ingestão contínua e clipping 9:16 em tempo real."""

    def __init__(
        self,
        session_id: str,
        url: str,
        session_dir: Path,
        pipeline_runner: Any,
        segment_duration_s: float = 10.0,
        retention_seconds: float = 1800.0,
        auto_clip: bool = False,
        auto_clip_mode: str = "auto_render",
        auto_clip_duration_s: float = 25.0,
        auto_clip_threshold_db: float = -12.0,
        auto_clip_keywords: Optional[List[str]] = None,
        default_render_opts: Optional[Dict[str, Any]] = None,
        stream_resolver: Optional[Callable[[str], str]] = None,
        transcribe_fn: Optional[Callable[[Path, str], Dict[str, Any]]] = None,
    ):
        self.session_id = session_id
        self.url = url
        self.session_dir = Path(session_dir)
        self.segments_dir = self.session_dir / "segments"
        self.windows_dir = self.session_dir / "windows"
        self.segments_dir.mkdir(parents=True, exist_ok=True)
        self.windows_dir.mkdir(parents=True, exist_ok=True)

        self.source_type = "screen" if is_screen_url(url) else "url"
        self.screen_spec: Optional[ScreenSpec] = None
        self.screen_backend: Optional[str] = None
        if self.source_type == "screen":
            # Captura local da tela: sem rede, logo sem SSRF. A pseudo-URL é validada pelo parser.
            self.screen_spec = parse_screen_url(url)
            self.platform = "screen"
        else:
            # Valida SSRF e plataforma antes de qualquer operação de rede
            YouTubeLiveIngestor(stream_url=url, buffer_dir=self.segments_dir)
            self.platform = YouTubeLiveIngestor.detect_platform(url)

        self.pipeline_runner = pipeline_runner
        self.segment_duration_s = max(2.0, float(segment_duration_s))
        self.retention_seconds = max(60.0, float(retention_seconds))
        self.auto_clip = bool(auto_clip)
        self.auto_clip_mode = "suggest_only" if auto_clip_mode == "suggest_only" else "auto_render"
        self.auto_clip_duration_s = max(5.0, float(auto_clip_duration_s))
        self.auto_clip_threshold_db = float(auto_clip_threshold_db)
        self.auto_clip_keywords = [k.strip().lower() for k in (auto_clip_keywords or []) if k and k.strip()]
        self.auto_clip_cooldown_s = max(20.0, self.auto_clip_duration_s)
        self.default_render_opts = dict(default_render_opts or {})
        self.stream_resolver = stream_resolver or resolve_live_stream_url
        self.transcribe_fn = transcribe_fn
        self.last_transcript_snippet: str = ""
        self.resolved_url: Optional[str] = None

        self.buffer = SegmentedBuffer(
            buffer_dir=self.segments_dir,
            stream_id=session_id,
            retention_seconds=self.retention_seconds,
        )
        self.clock = VirtualClock(start_time=0.0)
        self.marker = ManualMarker(
            buffer=self.buffer,
            clock=self.clock,
            pre_window_s=self.auto_clip_duration_s,
            post_window_s=15.0,
        )

        self.ffmpeg_bin = shutil.which("ffmpeg") or "ffmpeg"
        self.ffprobe_bin = shutil.which("ffprobe") or "ffprobe"
        self._proc: Optional[subprocess.Popen] = None
        self._preview_proc: Optional[subprocess.Popen] = None
        self._ffmpeg_log_file = None
        self._ffmpeg_log_path = self.session_dir / "ffmpeg_live.log"
        self._monitor_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self._render_semaphore = threading.Semaphore(2)
        self._active_renders = 0
        self._active_cuts: Dict[str, Dict[str, Any]] = {}
        self._kw_busy = False
        self._recent_db_history: deque[float] = deque(maxlen=18)

        self.running = False
        self.started_at = time.time()
        self.last_error: Optional[str] = None
        self.registered_indices: set[int] = set()
        self._next_t_start: float = 0.0
        self._candidate_render_opts: Dict[str, Dict[str, Any]] = {}
        self.clips_generated: List[Dict[str, Any]] = []
        self.suggested_cuts: List[Dict[str, Any]] = []
        self._last_auto_clip_s: float = -999.0

    def _terminate_preview_proc(self) -> None:
        with self._lock:
            p = self._preview_proc
            self._preview_proc = None
        if p and p.poll() is None:
            try:
                p.terminate()
                p.wait(timeout=2)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass

    @staticmethod
    def _build_ffmpeg_input_args(resolved_url: str, realtime_local: bool = False) -> List[str]:
        urls = [u.strip() for u in (resolved_url or "").splitlines() if u.strip()]
        if not urls:
            raise ValueError("Nenhuma URL de stream resolvida para captura.")
        args: List[str] = []
        for u in urls[:2]:
            if u.startswith(("http://", "https://")):
                args.extend(["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"])
            elif realtime_local:
                args.append("-re")
            args.extend(["-i", u])
        if len(urls) >= 2:
            args.extend(["-map", "0:v:0", "-map", "1:a:0"])
        return args

    def _start_screen(self) -> None:
        """Grava a tela (e áudio opcional) em segmentos, com falha rápida se o FFmpeg não conseguir capturar."""
        spec = self.screen_spec
        if spec is None:
            raise RuntimeError("Captura de tela sem configuração.")
        backend = resolve_backend(spec, self.ffmpeg_bin)
        self.screen_backend = backend
        self.resolved_url = self.url
        cmd = build_capture_command(
            spec,
            self.ffmpeg_bin,
            str(self.segments_dir / "seg_%05d.ts"),
            self.segment_duration_s,
            backend=backend,
        )

        self._stop_event.clear()
        self.last_error = None
        self._ffmpeg_log_file = open(self._ffmpeg_log_path, "w", encoding="utf-8", errors="replace")
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=self._ffmpeg_log_file,
            text=True,
        )
        # Janela inexistente, dispositivo de áudio ocupado ou backend indisponível fazem o FFmpeg sair em segundos.
        self._stop_event.wait(1.5)
        if self._proc.poll() is not None:
            try:
                self._ffmpeg_log_file.flush()
                tail = self._ffmpeg_log_path.read_text(encoding="utf-8", errors="replace")[-600:].strip()
            except Exception:
                tail = ""
            try:
                self._ffmpeg_log_file.close()
            except Exception:
                pass
            self._ffmpeg_log_file = None
            raise RuntimeError(
                f"Não foi possível iniciar a captura de tela ({backend}). "
                f"{tail or 'Verifique o alvo (janela/tela) e o dispositivo de áudio.'}"
            )
        self.running = True
        self.started_at = time.time()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name=f"LiveMonitor-{self.session_id}",
        )
        self._monitor_thread.start()

    def start(self) -> None:
        """Resolve o stream e inicia captura contínua em segmentos via FFmpeg."""
        if self.source_type == "screen":
            self._start_screen()
            return
        resolved_url = self.stream_resolver(self.url)
        self.resolved_url = resolved_url
        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        cmd.extend(self._build_ffmpeg_input_args(resolved_url, realtime_local=False))
        cmd.extend([
            "-c",
            "copy",
            "-f",
            "segment",
            "-segment_time",
            str(self.segment_duration_s),
            "-reset_timestamps",
            "1",
            str(self.segments_dir / "seg_%05d.ts"),
        ])

        self._stop_event.clear()
        self.last_error = None
        self._ffmpeg_log_file = open(self._ffmpeg_log_path, "w", encoding="utf-8", errors="replace")
        self._proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=self._ffmpeg_log_file,
            text=True,
        )
        self.running = True
        self.started_at = time.time()
        self._monitor_thread = threading.Thread(
            target=self._monitor_loop,
            daemon=True,
            name=f"LiveMonitor-{self.session_id}",
        )
        self._monitor_thread.start()

    def iter_preview_fmp4(self, chunk_size: int = 16384):
        """Gera fluxo MP4 fragmentado (fMP4) ao vivo para o monitor <video> no navegador."""
        if self.source_type == "screen":
            return  # sem monitor para captura de tela: evitaria o efeito espelho (tela dentro da tela)
        target_url = self.resolved_url or self.stream_resolver(self.url)
        self._terminate_preview_proc()

        cmd = [
            self.ffmpeg_bin,
            "-hide_banner",
            "-loglevel",
            "error",
        ]
        cmd.extend(self._build_ffmpeg_input_args(target_url, realtime_local=True))
        cmd.extend([
            "-vf",
            "scale=-2:480",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-tune",
            "zerolatency",
            "-g",
            "30",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-f",
            "mp4",
            "-movflags",
            "frag_keyframe+empty_moov+default_base_moof",
            "pipe:1",
        ])

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        with self._lock:
            self._preview_proc = proc
        try:
            while not self._stop_event.is_set() and proc.stdout is not None:
                data = proc.stdout.read(chunk_size)
                if not data:
                    break
                yield data
        finally:
            if proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
            if proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass
            with self._lock:
                if self._preview_proc is proc:
                    self._preview_proc = None

    def stop(self) -> None:
        """Encerra captura ao vivo de forma limpa e processa o último segmento gravado."""
        self._stop_event.set()
        self._terminate_preview_proc()
        proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if self._monitor_thread and self._monitor_thread.is_alive():
            self._monitor_thread.join(timeout=3)
        if self._ffmpeg_log_file is not None:
            try:
                self._ffmpeg_log_file.close()
            except Exception:
                pass
            self._ffmpeg_log_file = None
        self._scan_new_segments(include_last=True)
        self.running = False

    def _probe_segment_duration(self, seg_path: Path) -> float:
        try:
            proc = subprocess.run(
                [
                    self.ffprobe_bin,
                    "-v",
                    "error",
                    "-show_entries",
                    "format=duration",
                    "-of",
                    "default=noprint_wrappers=1:nokey=1",
                    str(seg_path),
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            val = float((proc.stdout or "").strip())
            if val > 0.1:
                return val
        except Exception:
            pass
        return self.segment_duration_s

    def _scan_new_segments(self, include_last: bool = False) -> List[int]:
        """Registra no SegmentedBuffer os arquivos seg_XXXXX.ts já finalizados."""
        files = sorted(self.segments_dir.glob("seg_*.ts"))
        if not files:
            return []

        ready_files = files if include_last else files[:-1]
        novos: List[int] = []
        for f in ready_files:
            m = re.match(r"seg_(\d+)\.ts$", f.name)
            if not m:
                continue
            idx = int(m.group(1))
            if idx in self.registered_indices or not f.exists() or f.stat().st_size == 0:
                continue
            dur = self._probe_segment_duration(f)
            t_ini = self._next_t_start
            t_fim = round(t_ini + dur, 3)
            self._next_t_start = t_fim
            self.buffer.add_segment(
                segment_id=idx,
                filename=f.name,
                timestamp_inicio=t_ini,
                timestamp_fim=t_fim,
            )
            self.registered_indices.add(idx)
            novos.append(idx)
            if t_fim > self.clock.current_time():
                self.clock.seek(t_fim)
        return novos

    def _evaluate_auto_clip_trigger(self, seg_path: Path) -> Optional[str]:
        """Avalia pico de áudio relativo à média móvel e, em thread separada, palavras-chave."""
        max_db = _measure_segment_volume_db(self.ffmpeg_bin, seg_path)
        target_emb = self.default_render_opts.get("target_face_embedding")
        face_mode = str(self.default_render_opts.get("face_priority_mode") or "off")
        face_matched = False
        if face_mode == "target_face" and target_emb:
            try:
                from fastclipper.layouts.facecam_detector import FacecamDetector

                f_score = FacecamDetector().score_clip_face_priority(seg_path, timestamp_s=0.5, target_embedding=target_emb)
                face_matched = bool(f_score.get("priority_matched"))
            except Exception:
                face_matched = False

        if max_db is not None:
            effective_thresh = (self.auto_clip_threshold_db - 3.5) if face_matched else self.auto_clip_threshold_db
            is_spike = max_db > effective_thresh
            if len(self._recent_db_history) >= 3:
                moving_avg = sum(self._recent_db_history) / len(self._recent_db_history)
                req_delta = 1.5 if face_matched else 3.0
                is_spike = is_spike and (max_db >= moving_avg + req_delta)
            self._recent_db_history.append(max_db)
            if is_spike:
                if face_matched:
                    return f"Auto Destaque Facial ({max_db:.1f} dB)"
                return f"Auto Pico ({max_db:.1f} dB)"

        if self.auto_clip_keywords and self.transcribe_fn is not None:
            try:
                lang = str(self.default_render_opts.get("language", "pt") or "pt")
                tr = self.transcribe_fn(seg_path, lang) or {}
                txt = str(tr.get("full_text", "") or "").strip()
                if txt:
                    self.last_transcript_snippet = txt[-140:]
                    low = txt.lower()
                    for kw in self.auto_clip_keywords:
                        if re.search(rf"\b{re.escape(kw)}\b", low):
                            return f"Auto Palavra: {kw}"
            except Exception as exc:
                logger.warning("Erro ao avaliar palavras-chave no segmento ao vivo: %s", exc)
        return None

    def _async_auto_clip_check(self, seg_path: Path, now_t: float) -> None:
        try:
            triggered_title = self._evaluate_auto_clip_trigger(seg_path)
            if triggered_title and (now_t - self._last_auto_clip_s >= self.auto_clip_cooldown_s):
                self._last_auto_clip_s = now_t
                ini = max(0.0, now_t - self.auto_clip_duration_s)
                if self.auto_clip_mode == "suggest_only":
                    sug_entry = {
                        "suggestion_id": f"sug_{uuid.uuid4().hex[:8]}",
                        "titulo": triggered_title,
                        "inicio_s": round(ini, 2),
                        "fim_s": round(now_t, 2),
                        "transcript_snippet": self.last_transcript_snippet,
                        "created_at": time.time(),
                    }
                    with self._lock:
                        self.suggested_cuts.append(sug_entry)
                else:
                    threading.Thread(
                        target=self._render_window_worker,
                        args=(ini, now_t, triggered_title, self.default_render_opts, None),
                        daemon=True,
                    ).start()
        finally:
            self._kw_busy = False

    def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                novos = self._scan_new_segments(include_last=False)
                now_t = self.clock.current_time()

                # Verifica marcações que aguardavam post_window
                prontos = self.marker.check_pending_candidates(current_time=now_t, stream_finished=False)
                for cand in prontos:
                    opts = self._candidate_render_opts.pop(cand.id, self.default_render_opts)
                    threading.Thread(
                        target=self._render_window_worker,
                        args=(cand.inicio_s, cand.fim_s, cand.titulo, opts, cand.id),
                        daemon=True,
                    ).start()

                # Auto-clipping em worker separado para nunca atrasar o loop de monitoramento (N11)
                if self.auto_clip and novos and now_t >= 4.0 and not self._kw_busy and (now_t - self._last_auto_clip_s >= self.auto_clip_cooldown_s):
                    last_seg_file = self.segments_dir / f"seg_{novos[-1]:05d}.ts"
                    self._kw_busy = True
                    threading.Thread(
                        target=self._async_auto_clip_check,
                        args=(last_seg_file, now_t),
                        daemon=True,
                    ).start()

                self.buffer.prune_expired(now_t)

                # Verifica se o processo FFmpeg encerrou inesperadamente
                if self._proc and self._proc.poll() is not None:
                    self._scan_new_segments(include_last=True)
                    prontos_fim = self.marker.check_pending_candidates(
                        current_time=self.clock.current_time(),
                        stream_finished=True,
                    )
                    for cand in prontos_fim:
                        opts = self._candidate_render_opts.pop(cand.id, self.default_render_opts)
                        self._render_window_worker(cand.inicio_s, cand.fim_s, cand.titulo, opts, cand.id)
                    if self._proc.returncode not in (0, None) and not self._stop_event.is_set():
                        stderr_txt = ""
                        try:
                            if self._ffmpeg_log_file is not None:
                                self._ffmpeg_log_file.flush()
                            if self._ffmpeg_log_path.is_file():
                                stderr_txt = self._ffmpeg_log_path.read_text(encoding="utf-8", errors="replace")[-1000:].strip()
                        except Exception:
                            pass
                        self.last_error = stderr_txt or f"FFmpeg encerrou com código {self._proc.returncode}"
                    self.running = False
                    break
            except Exception as exc:
                self.last_error = str(exc)
                logger.exception("Erro no monitor da live %s", self.session_id)

            self._stop_event.wait(1.0)

    def extract_window(self, inicio_s: float, fim_s: float, out_mp4: Path) -> Path:
        """Extrai o intervalo [inicio_s, fim_s] do buffer circular para um MP4 temporário."""
        avail = self.buffer.check_range_availability(inicio_s, fim_s)
        if not avail["available"]:
            raise RuntimeError(avail["reason"] or "Nenhum segmento disponível no buffer para este intervalo.")
        segs = self.buffer.get_segments_in_range(inicio_s, fim_s)
        if not segs:
            raise RuntimeError("Nenhum segmento disponível no buffer para este intervalo.")

        lock_id = f"extract_{uuid.uuid4().hex[:8]}"
        self.buffer.lock_range(inicio_s, fim_s, lock_id)
        try:
            concat_file = self.windows_dir / f"concat_{lock_id}.txt"
            lines = []
            for seg in segs:
                seg_abs = (self.segments_dir / seg.filename).resolve().as_posix().replace("'", "'\\''")
                lines.append(f"file '{seg_abs}'")
            concat_file.write_text("\n".join(lines), encoding="utf-8")

            rel_start = max(0.0, inicio_s - segs[0].timestamp_inicio)
            duration = max(1.0, fim_s - inicio_s)

            cmd_reenc = [
                self.ffmpeg_bin,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-ss",
                f"{rel_start:.3f}",
                "-t",
                f"{duration:.3f}",
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "20",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ]
            res = subprocess.run(cmd_reenc, capture_output=True, text=True, timeout=120)
            if res.returncode != 0 or not out_mp4.exists() or out_mp4.stat().st_size == 0:
                raise RuntimeError(f"Falha ao extrair janela do buffer: {res.stderr}")
            return out_mp4
        finally:
            self.buffer.unlock_range(lock_id)
            try:
                concat_file.unlink(missing_ok=True)
            except Exception:
                pass

    def _set_cut_stage(self, cut_id: str, stage: str) -> None:
        with self._lock:
            if cut_id in self._active_cuts:
                self._active_cuts[cut_id]["stage"] = stage

    def _render_window_worker(
        self,
        inicio_s: float,
        fim_s: float,
        titulo: str,
        render_opts: Dict[str, Any],
        candidate_id: Optional[str] = None,
        pre_lock_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        cut_id = pre_lock_id or f"cut_{uuid.uuid4().hex[:8]}"
        window_mp4 = self.windows_dir / f"win_{uuid.uuid4().hex[:8]}.mp4"
        self.buffer.lock_range(inicio_s, fim_s, lock_id=cut_id)
        with self._lock:
            self._active_renders += 1
            self._active_cuts[cut_id] = {
                "cut_id": cut_id,
                "titulo": titulo,
                "inicio_s": round(inicio_s, 2),
                "fim_s": round(fim_s, 2),
                "stage": "aguardando_fila",
                "started_at": time.time(),
            }
        self._render_semaphore.acquire()
        try:
            self._set_cut_stage(cut_id, "extraindo_buffer")
            self.extract_window(inicio_s, fim_s, window_mp4)
            dur = max(1.0, fim_s - inicio_s)
            opts = {**self.default_render_opts, **(render_opts or {})}
            burn_subs = bool(opts.get("burn_subtitles", False))
            subtitles_words = opts.get("subtitles")
            transcript_text = ""

            if burn_subs and not subtitles_words and self.transcribe_fn is not None:
                self._set_cut_stage(cut_id, "transcrevendo")
                try:
                    lang = str(opts.get("language", "pt") or "pt")
                    tr = self.transcribe_fn(window_mp4, lang) or {}
                    subtitles_words = tr.get("words") or None
                    transcript_text = str(tr.get("full_text", "") or "")
                except Exception as exc:
                    logger.warning("Falha na transcrição automática do clipe ao vivo: %s", exc)

            self._set_cut_stage(cut_id, "renderizando")
            params = {
                "video_path": str(window_mp4),
                "inicio_s": 0.0,
                "fim_s": dur,
                "layout": opts.get("layout", "stacked"),
                "facecam_rect": opts.get("facecam_rect"),
                "gameplay_rect": opts.get("gameplay_rect"),
                "stacked_facecam_height": int(opts.get("stacked_facecam_height", 720)),
                "aspect_ratio": opts.get("aspect_ratio", "9:16"),
                "solo_align": opts.get("solo_align", "center"),
                "face_priority_mode": opts.get("face_priority_mode", "off"),
                "target_face_embedding": opts.get("target_face_embedding"),
                "subtitles": subtitles_words,
                "subtitles_are_absolute": False,
                "subtitle_preset": opts.get("subtitle_preset", "minimal_clean"),
                "burn_subtitles": burn_subs and bool(subtitles_words),
                "hook_title": opts.get("hook_title"),
                "enhance_voice": bool(opts.get("enhance_voice", False)),
                "progress_bar": bool(opts.get("progress_bar", False)),
                "normalize_audio": bool(opts.get("normalize_audio", False)),
                "watermark_text": opts.get("watermark_text"),
                "dynamic_scene_switch": bool(opts.get("dynamic_scene_switch", False)),
                "obs_timeline": getattr(self, "obs_timeline", None),
                "obs_clip_start_epoch_s": (self.started_at + inicio_s) if self.started_at else None,
                "obs_clip_end_epoch_s": (self.started_at + fim_s) if self.started_at else None,
            }
            result = self.pipeline_runner.render_clip(params)
            if result.success and result.output_video_path:
                fname = Path(result.output_video_path).name
                entry = {
                    "filename": fname,
                    "titulo": titulo,
                    "inicio_s": round(inicio_s, 2),
                    "fim_s": round(fim_s, 2),
                    "download_url": f"/api/v1/studio/video/{fname}",
                    "transcript_text": transcript_text,
                    "approved": False,
                    "created_at": time.time(),
                }
                extra_entries = []
                for ex in (result.metadata or {}).get("extra_outputs", []):
                    ex_name = ex.get("filename")
                    if ex_name:
                        extra_entries.append({
                            "filename": ex_name,
                            "titulo": f"{titulo} ({ex.get('aspect_ratio', '16:9')})",
                            "inicio_s": round(inicio_s, 2),
                            "fim_s": round(fim_s, 2),
                            "download_url": f"/api/v1/studio/video/{ex_name}",
                            "transcript_text": transcript_text,
                            "approved": False,
                            "created_at": time.time(),
                        })
                with self._lock:
                    self.clips_generated.append(entry)
                    self.clips_generated.extend(extra_entries)
                    self.last_error = None
                if candidate_id and candidate_id in self.marker._candidates:
                    self.marker._candidates[candidate_id].status = CandidateStatus.CONCLUIDO
                    self.buffer.unlock_range(lock_id=candidate_id)
                return entry
            else:
                self.last_error = result.error or "Falha ao renderizar clipe ao vivo."
                return {"error": self.last_error}
        except Exception as exc:
            self.last_error = str(exc)
            return {"error": self.last_error}
        finally:
            try:
                self.buffer.unlock_range(lock_id=cut_id)
            except Exception:
                pass
            if candidate_id:
                try:
                    self.buffer.unlock_range(lock_id=candidate_id)
                except Exception:
                    pass
            self._render_semaphore.release()
            with self._lock:
                self._active_renders = max(0, self._active_renders - 1)
                self._active_cuts.pop(cut_id, None)
            try:
                window_mp4.unlink(missing_ok=True)
            except Exception:
                pass

    def mark_and_clip(
        self,
        pre_s: float = 25.0,
        post_s: float = 0.0,
        titulo: str = "Corte ao Vivo",
        render_opts: Optional[Dict[str, Any]] = None,
        background: bool = True,
    ) -> Dict[str, Any]:
        """Cria um corte instantâneo do buffer ou agenda marcação aguardando post_s."""
        self._scan_new_segments(include_last=not self.running)
        now_t = self.clock.current_time()
        if len(self.buffer) == 0 or now_t <= 0.5:
            raise RuntimeError("Buffer ao vivo ainda não possui segmentos suficientes. Aguarde alguns segundos.")

        if post_s <= 0.0:
            inicio_s = max(0.0, now_t - max(2.0, float(pre_s)))
            fim_s = now_t
            if background:
                threading.Thread(
                    target=self._render_window_worker,
                    args=(inicio_s, fim_s, titulo, render_opts or {}, None),
                    daemon=True,
                ).start()
                return {
                    "mode": "instant",
                    "status": "rendering",
                    "inicio_s": round(inicio_s, 2),
                    "fim_s": round(fim_s, 2),
                }
            res = self._render_window_worker(inicio_s, fim_s, titulo, render_opts or {}, None)
            return {"mode": "instant", "status": "done" if "filename" in res else "error", **res}

        cand = self.marker.mark(
            timestamp=now_t,
            titulo=titulo,
            pre_s=max(2.0, float(pre_s)),
            post_s=float(post_s),
        )
        self._candidate_render_opts[cand.id] = dict(render_opts or {})
        return {
            "mode": "post_window",
            "candidate_id": cand.id,
            "status": cand.status.value,
            "inicio_s": cand.inicio_s,
            "fim_s": cand.fim_s,
        }

    def update_settings(
        self,
        auto_clip: Optional[bool] = None,
        auto_clip_mode: Optional[str] = None,
        auto_clip_duration_s: Optional[float] = None,
        auto_clip_threshold_db: Optional[float] = None,
        auto_clip_keywords: Optional[List[str]] = None,
        default_render_opts: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atualiza controles de auto-clipping e formato em tempo real sem parar a captura."""
        with self._lock:
            if auto_clip is not None:
                self.auto_clip = bool(auto_clip)
            if auto_clip_mode in ("auto_render", "suggest_only"):
                self.auto_clip_mode = auto_clip_mode
            if auto_clip_duration_s is not None:
                self.auto_clip_duration_s = max(5.0, float(auto_clip_duration_s))
                self.marker.pre_window_s = self.auto_clip_duration_s
            if auto_clip_threshold_db is not None:
                self.auto_clip_threshold_db = float(auto_clip_threshold_db)
            if auto_clip_keywords is not None:
                self.auto_clip_keywords = [k.strip().lower() for k in auto_clip_keywords if k and k.strip()]
            if default_render_opts:
                self.default_render_opts.update(default_render_opts)
        return self.get_status()

    def cancel_pending_mark(self, candidate_id: str) -> bool:
        """Cancela uma marcação que estava aguardando janela posterior (+15s)."""
        cand = self.marker.get_candidate(candidate_id)
        if not cand or cand.status != CandidateStatus.AGUARDANDO_POST_WINDOW:
            return False
        self.marker.reject(candidate_id)
        with self._lock:
            self._candidate_render_opts.pop(candidate_id, None)
        return True

    def approve_suggestion(
        self,
        suggestion_id: str,
        render_opts: Optional[Dict[str, Any]] = None,
        background: bool = True,
    ) -> Dict[str, Any]:
        """Aprova uma sugestão de corte automático e inicia a renderização."""
        target = None
        with self._lock:
            for item in self.suggested_cuts:
                if item.get("suggestion_id") == suggestion_id:
                    target = dict(item)
                    break
        if not target:
            raise KeyError(f"Sugestão não encontrada: {suggestion_id}")

        ini = float(target["inicio_s"])
        fim = float(target["fim_s"])
        avail = self.buffer.check_range_availability(ini, fim)
        if not avail["available"]:
            raise RuntimeError(
                avail["reason"]
                or "Os fotogramas desta sugestão já saíram do buffer da live e não podem ser exportados."
            )

        with self._lock:
            self.suggested_cuts = [s for s in self.suggested_cuts if s.get("suggestion_id") != suggestion_id]

        cut_lock_id = f"cut_{uuid.uuid4().hex[:8]}"
        self.buffer.lock_range(ini, fim, lock_id=cut_lock_id)

        titulo = str(target.get("titulo") or "Corte Aprovado")
        if background:
            threading.Thread(
                target=self._render_window_worker,
                args=(ini, fim, titulo, render_opts or {}, None, cut_lock_id),
                daemon=True,
            ).start()
            return {"status": "rendering", "suggestion_id": suggestion_id, "inicio_s": ini, "fim_s": fim}
        res = self._render_window_worker(ini, fim, titulo, render_opts or {}, None, cut_lock_id)
        return {"status": "done" if "filename" in res else "error", **res}

    def dismiss_suggestion(self, suggestion_id: str) -> bool:
        """Descarta uma sugestão automática sem renderizar."""
        with self._lock:
            before = len(self.suggested_cuts)
            self.suggested_cuts = [s for s in self.suggested_cuts if s.get("suggestion_id") != suggestion_id]
            return len(self.suggested_cuts) < before

    def approve_clip(self, filename: str) -> bool:
        """Marca um clipe gerado na live como aprovado/mantido."""
        found = False
        with self._lock:
            for c in self.clips_generated:
                if c.get("filename") == filename:
                    c["approved"] = True
                    found = True
        return found

    def remove_clip_entry(self, filename: str) -> bool:
        """Remove o registro de um clipe descartado da lista da sessão ao vivo."""
        with self._lock:
            before = len(self.clips_generated)
            self.clips_generated = [c for c in self.clips_generated if c.get("filename") != filename]
            return len(self.clips_generated) < before

    def export_buffer_replay(
        self,
        dest_dir: Path,
        inicio_s: Optional[float] = None,
        fim_s: Optional[float] = None,
        duration_s: float = 45.0,
        required_start_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Extrai um trecho bruto do buffer da live para ajuste fino (I/O) no player principal do Studio."""
        self._scan_new_segments(include_last=not self.running)
        now_t = self.clock.current_time()
        cov = self.buffer.get_coverage()
        if len(self.buffer) == 0 or now_t <= 0.5 or cov is None:
            raise RuntimeError("Buffer ao vivo ainda não possui vídeo suficiente para replay.")

        buf_start, buf_end = cov
        if inicio_s is not None and fim_s is not None:
            requested_ini = max(0.0, float(inicio_s))
            fim = min(buf_end, float(fim_s))
        else:
            fim = buf_end
            requested_ini = max(0.0, fim - max(3.0, float(duration_s)))

        if fim <= buf_start:
            raise RuntimeError(
                f"Os fotogramas deste trecho já saíram do buffer da live (disponível a partir de {buf_start:.1f}s)."
            )

        if required_start_s is not None and buf_start > float(required_start_s) + 0.25:
            falta = buf_start - float(required_start_s)
            raise RuntimeError(
                f"Os fotogramas iniciais desta sugestão já saíram do buffer da live "
                f"(faltam {falta:.1f}s; buffer disponível a partir de {buf_start:.1f}s)."
            )

        truncated_start_s = 0.0
        ini = requested_ini
        if buf_start > requested_ini + 0.25:
            ini = buf_start
            truncated_start_s = round(buf_start - requested_ini, 2)

        if fim - ini < 1.0 and inicio_s is None:
            ini = max(buf_start, fim - 5.0)
        if fim <= ini:
            raise RuntimeError("Intervalo de replay inválido para o buffer atual.")

        anchor_start = float(required_start_s) if required_start_s is not None else ini
        rollback_2s_available = buf_start <= max(0.0, anchor_start - 2.0) + 0.25
        warning: Optional[str] = None
        if not rollback_2s_available:
            warning = (
                f"Fotogramas anteriores já saíram do buffer da live (disponível a partir de {buf_start:.1f}s): "
                "não é possível recuar 2s no ponto de entrada antes da exportação."
            )
        elif truncated_start_s > 0.0:
            warning = (
                f"Parte da margem inicial ({truncated_start_s:.1f}s) já saiu do buffer da live "
                f"(disponível a partir de {buf_start:.1f}s)."
            )

        dest_dir = Path(dest_dir)
        dest_dir.mkdir(parents=True, exist_ok=True)
        out_name = f"live_replay_{self.session_id}_{int(ini)}s_{int(fim)}s.mp4"
        out_path = (dest_dir / out_name).resolve()
        self.extract_window(ini, fim, out_path)
        return {
            "file_path": str(out_path),
            "filename": out_name,
            "inicio_s": round(ini, 2),
            "fim_s": round(fim, 2),
            "duration_s": round(fim - ini, 2),
            "requested_inicio_s": round(requested_ini, 2),
            "buffer_start_s": round(buf_start, 2),
            "buffer_end_s": round(buf_end, 2),
            "truncated_start_s": truncated_start_s,
            "rollback_2s_available": rollback_2s_available,
            "warning": warning,
        }

    def get_status(self) -> Dict[str, Any]:
        now_t = self.clock.current_time()
        now_wall = time.time()
        pending_items = []
        for c in self.marker.list_candidates(status=CandidateStatus.AGUARDANDO_POST_WINDOW):
            pending_items.append({
                "candidate_id": c.id,
                "titulo": c.titulo,
                "inicio_s": c.inicio_s,
                "fim_s": c.fim_s,
                "remaining_s": round(max(0.0, c.fim_s - now_t), 1),
            })
        with self._lock:
            clips = list(self.clips_generated)
            raw_suggestions = [dict(s) for s in self.suggested_cuts[-15:]]
            active_cuts = [
                {
                    **item,
                    "elapsed_s": round(max(0.0, now_wall - float(item.get("started_at", now_wall))), 1),
                }
                for item in sorted(self._active_cuts.values(), key=lambda x: x.get("started_at", 0.0))
            ]

        cov = self.buffer.get_coverage()
        suggestions = []
        for s in raw_suggestions:
            ini = float(s.get("inicio_s", 0.0))
            fim = float(s.get("fim_s", 0.0))
            avail = self.buffer.check_range_availability(ini, fim)
            rb = self.buffer.check_range_availability(max(0.0, ini - 2.0), fim)
            s["buffer_available"] = avail["available"]
            s["can_rollback_2s"] = rb["available"]
            s["buffer_start_s"] = avail["buffer_start_s"]
            if not avail["available"]:
                s["availability_warning"] = avail["reason"]
            elif not rb["available"]:
                s["availability_warning"] = (
                    f"Aviso: os 2s anteriores à entrada ({max(0.0, ini - 2.0):.1f}s) "
                    "já saíram do buffer da live."
                )
            else:
                s["availability_warning"] = None
            suggestions.append(s)

        return {
            "active": self.running,
            "session_id": self.session_id,
            "url": self.url,
            "platform": self.platform,
            "source_type": self.source_type,
            "screen": (
                {
                    "target": self.screen_spec.target,
                    "fps": self.screen_spec.fps,
                    "audio_device": self.screen_spec.audio_device,
                    "backend": self.screen_backend,
                }
                if self.screen_spec
                else None
            ),
            "running": self.running,
            "elapsed_s": round(now_wall - self.started_at, 1) if self.started_at else 0.0,
            "segments_count": len(self.buffer),
            "buffer_duration_s": round(now_t, 1),
            "buffer_range": {"start_s": round(cov[0], 2), "end_s": round(cov[1], 2)} if cov else None,
            "auto_clip": self.auto_clip,
            "auto_clip_mode": self.auto_clip_mode,
            "auto_clip_threshold_db": self.auto_clip_threshold_db,
            "auto_clip_keywords": list(self.auto_clip_keywords),
            "last_transcript_snippet": self.last_transcript_snippet,
            "active_cuts": active_cuts,
            "pending_marks": len(pending_items),
            "pending_items": pending_items,
            "suggested_cuts": suggestions,
            "clips_generated": len(clips),
            "recent_clips": clips[-15:],
            "last_error": self.last_error,
        }


class LiveManager:
    """Controlador singleton de sessão ao vivo do Studio."""

    def __init__(
        self,
        projects_root: Path,
        pipeline_runner: Any,
        transcribe_fn: Optional[Callable[[Path, str], Dict[str, Any]]] = None,
    ):
        self.projects_root = Path(projects_root)
        self.pipeline_runner = pipeline_runner
        self.transcribe_fn = transcribe_fn
        self._lock = threading.Lock()
        self.current_session: Optional[LiveClipSession] = None

    def start_session(
        self,
        url: str,
        segment_duration_s: float = 10.0,
        retention_seconds: float = 1800.0,
        auto_clip: bool = False,
        auto_clip_mode: str = "auto_render",
        auto_clip_duration_s: float = 25.0,
        auto_clip_threshold_db: float = -12.0,
        auto_clip_keywords: Optional[List[str]] = None,
        default_render_opts: Optional[Dict[str, Any]] = None,
        stream_resolver: Optional[Callable[[str], str]] = None,
    ) -> LiveClipSession:
        with self._lock:
            if self.current_session and self.current_session.running:
                self.current_session.stop()

            session_id = f"live_{int(time.time())}_{uuid.uuid4().hex[:6]}"
            session_dir = self.projects_root / "proj_default" / "live" / session_id
            session = LiveClipSession(
                session_id=session_id,
                url=url,
                session_dir=session_dir,
                pipeline_runner=self.pipeline_runner,
                segment_duration_s=segment_duration_s,
                retention_seconds=retention_seconds,
                auto_clip=auto_clip,
                auto_clip_mode=auto_clip_mode,
                auto_clip_duration_s=auto_clip_duration_s,
                auto_clip_threshold_db=auto_clip_threshold_db,
                auto_clip_keywords=auto_clip_keywords,
                default_render_opts=default_render_opts,
                stream_resolver=stream_resolver,
                transcribe_fn=self.transcribe_fn,
            )
            session.obs_timeline = getattr(self, "obs_timeline", None)
            session.start()
            self.current_session = session
            return session

    def stop_session(self) -> Dict[str, Any]:
        with self._lock:
            if not self.current_session:
                return {"stopped": False, "active": False}
            self.current_session.stop()
            return {"stopped": True, **self.current_session.get_status()}

    def mark_clip(
        self,
        pre_s: float = 25.0,
        post_s: float = 0.0,
        titulo: str = "Corte ao Vivo",
        render_opts: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        session = self.current_session
        if not session:
            raise RuntimeError("Nenhuma transmissão ao vivo iniciada no momento.")
        return session.mark_and_clip(pre_s=pre_s, post_s=post_s, titulo=titulo, render_opts=render_opts)

    def update_settings(self, **kwargs: Any) -> Dict[str, Any]:
        session = self.current_session
        if not session:
            raise RuntimeError("Nenhuma transmissão ao vivo ativa.")
        return session.update_settings(**kwargs)

    def reset_session(self) -> bool:
        """Descarta a sessão encerrada (e seus clipes registrados). Recusa se houver live rodando."""
        with self._lock:
            sessao = self.current_session
            if sessao is not None and getattr(sessao, "running", False):
                return False
            self.current_session = None
            return True

    def remove_clip_entry(self, filename: str) -> bool:
        session = self.current_session
        if not session:
            return False
        return session.remove_clip_entry(filename)

    def get_status(self) -> Dict[str, Any]:
        session = self.current_session
        if not session:
            return {
                "active": False,
                "running": False,
                "segments_count": 0,
                "buffer_duration_s": 0.0,
                "auto_clip": False,
                "auto_clip_mode": "auto_render",
                "active_cuts": [],
                "pending_marks": 0,
                "pending_items": [],
                "suggested_cuts": [],
                "clips_generated": 0,
                "recent_clips": [],
                "last_error": None,
            }
        return session.get_status()

    def cleanup_old_buffers(self) -> Dict[str, Any]:
        """Remove diretórios de buffer de lives encerradas para liberar espaço em disco."""
        live_root = self.projects_root / "proj_default" / "live"
        if not live_root.exists():
            return {"removed_sessions": 0, "freed_mb": 0.0}

        active_id = (
            self.current_session.session_id
            if self.current_session and (self.current_session.running or self.current_session._active_renders > 0)
            else None
        )
        removed = 0
        freed_bytes = 0
        for child in live_root.iterdir():
            if not child.is_dir():
                continue
            if active_id and child.name == active_id:
                continue
            for f in child.rglob("*"):
                if f.is_file():
                    try:
                        freed_bytes += f.stat().st_size
                    except OSError:
                        pass
            shutil.rmtree(child, ignore_errors=True)
            removed += 1
        return {"removed_sessions": removed, "freed_mb": round(freed_bytes / (1024 * 1024), 2)}
