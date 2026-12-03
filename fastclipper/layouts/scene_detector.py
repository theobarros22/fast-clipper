"""
Detecção de troca de cena para validação de integridade de layout 9:16.

Monitora mudanças de tomada/cena via FFmpeg ou análise de frames. Se ocorrer
uma transição abrupta em um clipe que utiliza layout fixo (ex: o streamer entra
em menu ou Just Chatting), emite alerta para revisão humana.
"""

import json
import logging
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from fastclipper.layouts.config import LayoutMode, Rectangle

logger = logging.getLogger(__name__)


@dataclass
class SceneCut:
    timestamp_s: float
    score: float
    relative_pts_s: Optional[float] = None


@dataclass
class SceneLayoutSegment:
    """Segmento contínuo de um clipe com seu modo de layout 9:16 definido."""

    start_s: float  # relativo ao início do clipe (0.0 .. duration_s)
    end_s: float
    mode: LayoutMode
    focus_center_x_ratio: Optional[float] = None
    reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "start_s": round(float(self.start_s), 3),
            "end_s": round(float(self.end_s), 3),
            "mode": self.mode.value,
            "focus_center_x_ratio": (
                round(float(self.focus_center_x_ratio), 4)
                if self.focus_center_x_ratio is not None
                else None
            ),
            "reason": self.reason,
        }


def classify_scene_mode(
    faces: List[Dict[str, Any]],
    facecam_rect: Rectangle,
    source_w: int,
    source_h: int,
) -> Tuple[LayoutMode, Optional[float], str]:
    """Classifica se um frame corresponde a gameplay com facecam fixa (STACKED) ou câmera cheia (SOLO).

    Retorna `(mode, focus_center_x_ratio, reason)`.
    """
    if not faces:
        return LayoutMode.STACKED, None, "sem rosto detectado: mantendo empilhado"

    primary = faces[0]
    bbox = primary.get("bbox") or {}
    fx = float(bbox.get("x", 0.0))
    fy = float(bbox.get("y", 0.0))
    fw = float(bbox.get("w", 0.0))
    fh = float(bbox.get("h", 0.0))
    if fw <= 0.0 or fh <= 0.0:
        return LayoutMode.STACKED, None, "rosto sem dimensões válidas: mantendo empilhado"

    cx = fx + fw / 2.0
    cy = fy + fh / 2.0

    # Margem de 15% em torno do retângulo de facecam para tolerar leves movimentos do streamer
    margin_x = facecam_rect.w * 0.15
    margin_y = facecam_rect.h * 0.15
    inside_facecam = (
        (facecam_rect.x - margin_x) <= cx <= (facecam_rect.x + facecam_rect.w + margin_x)
        and (facecam_rect.y - margin_y) <= cy <= (facecam_rect.y + facecam_rect.h + margin_y)
    )

    area_ratio = float(primary.get("area_ratio") or ((fw * fh) / max(1.0, float(source_w * source_h))))
    height_ratio = fh / max(1.0, float(source_h))
    bigger_than_cam = fh > (facecam_rect.h * 1.15) or (area_ratio >= 0.045 and height_ratio >= 0.22)

    focus_x = float(primary.get("center_x_ratio") if primary.get("center_x_ratio") is not None else (cx / max(1.0, float(source_w))))
    focus_x = max(0.0, min(1.0, focus_x))

    if not inside_facecam or bigger_than_cam:
        return LayoutMode.SOLO, focus_x, "cena em câmera cheia detectada (Just Chatting)"

    return LayoutMode.STACKED, None, "rosto na facecam fixa (gameplay empilhado)"


class SceneDetector:
    """Detector de cortes de cena baseado no filtro nativo do FFmpeg."""

    def __init__(self, ffmpeg_bin: Optional[str] = None, default_threshold: float = 0.35):
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
        self.default_threshold = float(default_threshold)

    def detect_cuts(
        self,
        video_path: str | Path,
        start_s: float = 0.0,
        duration_s: Optional[float] = None,
        threshold: Optional[float] = None,
    ) -> List[SceneCut]:
        """Detecta timestamps de trocas de cena no intervalo especificado."""
        video = Path(video_path)
        if not video.is_file():
            raise FileNotFoundError(f"Arquivo de vídeo não encontrado: {video}")

        th = self.default_threshold if threshold is None else float(threshold)

        # Utiliza o filtro select='gt(scene,threshold)' com showinfo
        filtro = f"select='gt(scene,{th})',showinfo"

        cmd = [
            self.ffmpeg_bin,
            "-v", "info",
            "-ss", str(start_s),
        ]
        if duration_s is not None:
            cmd.extend(["-t", str(duration_s)])

        cmd.extend([
            "-i", str(video),
            "-vf", filtro,
            "-f", "null",
            "-",
        ])

        res = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
        # O showinfo imprime no stderr
        saida = res.stderr

        cortes: List[SceneCut] = []
        # Exemplo de linha do showinfo:
        # [Parsed_showinfo_1 @ ...] n:   1 pts: 180180 pts_time:6.006 ...
        padrao_pts = re.compile(r"pts_time:([0-9\.]+)")
        for linha in saida.splitlines():
            if "Parsed_showinfo" in linha and "pts_time:" in linha:
                m = padrao_pts.search(linha)
                if m:
                    offset_relativo = float(m.group(1))
                    ts_absoluto = round(start_s + offset_relativo, 6)
                    cortes.append(
                        SceneCut(
                            timestamp_s=ts_absoluto,
                            score=th,
                            relative_pts_s=offset_relativo,
                        )
                    )

        return cortes

    def validate_layout_stability(
        self,
        video_path: str | Path,
        start_s: float,
        duration_s: float,
        has_facecam: bool = True,
    ) -> dict:
        """Verifica se há trocas de cena durante o clipe que invalidem o layout fixo."""
        cortes = self.detect_cuts(video_path, start_s=start_s, duration_s=duration_s)

        if not cortes:
            return {
                "stable": True,
                "requires_review": False,
                "cuts": [],
                "reason": None,
            }

        # Se houver troca de cena e o clipe usar facecam ou recorte específico, requer revisão
        motivo = (
            f"Detectada(s) {len(cortes)} troca(s) de cena no intervalo "
            f"[{start_s:.1f}s - {start_s + duration_s:.1f}s] em: "
            f"{', '.join(f'{c.timestamp_s:.2f}s' for c in cortes[:3])}"
        )
        if len(cortes) > 3:
            motivo += f" (+{len(cortes)-3} outros)"

        return {
            "stable": False,
            "requires_review": True if has_facecam else False,
            "cuts": [{"timestamp_s": c.timestamp_s, "score": c.score} for c in cortes],
            "reason": motivo,
        }

    def plan_dynamic_layout_segments(
        self,
        video_path: str | Path,
        start_s: float,
        duration_s: float,
        facecam_rect: Rectangle,
        source_w: int,
        source_h: int,
        threshold: Optional[float] = None,
        min_segment_s: float = 0.6,
        frame_classifier: Optional[Callable[[float], Tuple[LayoutMode, Optional[float], str]]] = None,
    ) -> List[SceneLayoutSegment]:
        """Divide um clipe por trocas de cena e decide STACKED vs SOLO para cada segmento.

        Segmentos consecutivos com o mesmo modo (e foco próximo) são fundidos para evitar
        cortes desnecessários no grafo FFmpeg.
        """
        dur = max(0.1, float(duration_s))
        cuts = self.detect_cuts(video_path, start_s=start_s, duration_s=dur, threshold=threshold)

        # Converte timestamps em fronteiras relativas [0.0 .. dur] preservando precisão exata de PTS
        boundaries: List[float] = [0.0]
        for cut in cuts:
            rel = (
                float(cut.relative_pts_s)
                if cut.relative_pts_s is not None
                else (float(cut.timestamp_s) - float(start_s))
            )
            if rel - boundaries[-1] >= min_segment_s and (dur - rel) >= min_segment_s:
                boundaries.append(rel)
        boundaries.append(dur)

        classifier = frame_classifier
        if classifier is None:
            classifier = self._build_frame_classifier(
                video_path=video_path,
                facecam_rect=facecam_rect,
                source_w=source_w,
                source_h=source_h,
            )

        raw_segments: List[SceneLayoutSegment] = []
        for seg_start, seg_end in zip(boundaries[:-1], boundaries[1:]):
            abs_mid = float(start_s) + (seg_start + seg_end) / 2.0
            try:
                mode, focus_x, reason = classifier(abs_mid)
            except Exception as exc:
                logger.warning("Falha ao classificar cena em %.2fs (%s); mantendo empilhado.", abs_mid, exc)
                mode, focus_x, reason = LayoutMode.STACKED, None, "fallback empilhado"
            raw_segments.append(
                SceneLayoutSegment(
                    start_s=seg_start,
                    end_s=seg_end,
                    mode=mode,
                    focus_center_x_ratio=focus_x,
                    reason=reason,
                )
            )

        # Funde segmentos vizinhos com o mesmo layout
        merged: List[SceneLayoutSegment] = []
        for seg in raw_segments:
            if merged and merged[-1].mode == seg.mode:
                same_focus = (
                    seg.mode != LayoutMode.SOLO
                    or merged[-1].focus_center_x_ratio is None
                    or seg.focus_center_x_ratio is None
                    or abs(merged[-1].focus_center_x_ratio - seg.focus_center_x_ratio) < 0.08
                )
                if same_focus:
                    merged[-1].end_s = seg.end_s
                    continue
            merged.append(seg)

        return merged

    def _build_frame_classifier(
        self,
        video_path: str | Path,
        facecam_rect: Rectangle,
        source_w: int,
        source_h: int,
    ) -> Callable[[float], Tuple[LayoutMode, Optional[float], str]]:
        from fastclipper.layouts.facecam_detector import FacecamDetector

        detector = FacecamDetector()
        vpath = str(video_path)

        def _classify(abs_timestamp_s: float) -> Tuple[LayoutMode, Optional[float], str]:
            try:
                import cv2  # type: ignore
            except ImportError:
                return LayoutMode.STACKED, None, "OpenCV indisponível: mantendo empilhado"

            cap = cv2.VideoCapture(vpath)
            try:
                cap.set(cv2.CAP_PROP_POS_MSEC, max(0.0, abs_timestamp_s * 1000.0))
                ok, frame = cap.read()
                if not ok or frame is None:
                    return LayoutMode.STACKED, None, "frame indisponível: mantendo empilhado"
            finally:
                cap.release()

            faces = detector.detect_faces_in_frame(
                frame,
                source_w=source_w,
                source_h=source_h,
                include_thumbnails=False,
            )
            return classify_scene_mode(faces, facecam_rect, source_w, source_h)

        return _classify


def resolve_clip_layout_segments(
    video_path: Optional[str | Path],
    start_s: float,
    duration_s: float,
    facecam_rect: Optional[Rectangle],
    source_w: int,
    source_h: int,
    ffmpeg_bin: Optional[str] = None,
    dynamic_scene_switch: bool = False,
    obs_timeline: Optional[Any] = None,
    obs_clip_start_epoch_s: Optional[float] = None,
    obs_clip_end_epoch_s: Optional[float] = None,
) -> List[SceneLayoutSegment]:
    """Seam único de planejamento de segmentos 9:16 (usado pelo Studio VOD e pelo LiveManager).

    Prioridade:
    1. Linha do tempo real do OBS WebSocket v5 (`obs_timeline`), quando conectada e com eventos —
       imune a stingers/crossfades e com custo zero de decodificação.
    2. Fallback visual via `SceneDetector` + `YuNet`, quando `dynamic_scene_switch=True`.
    """
    if (
        obs_timeline is not None
        and obs_clip_start_epoch_s is not None
        and obs_clip_end_epoch_s is not None
        and hasattr(obs_timeline, "to_layout_segments")
    ):
        try:
            obs_segs = obs_timeline.to_layout_segments(
                clip_start_s=float(obs_clip_start_epoch_s),
                clip_end_s=float(obs_clip_end_epoch_s),
            )
            if obs_segs:
                return obs_segs
        except Exception as exc:
            logger.warning("Falha ao consultar ObsSceneTimeline (%s); tentando fallback visual.", exc)

    if dynamic_scene_switch and video_path is not None and facecam_rect is not None:
        detector = SceneDetector(ffmpeg_bin=ffmpeg_bin)
        return detector.plan_dynamic_layout_segments(
            video_path=video_path,
            start_s=start_s,
            duration_s=duration_s,
            facecam_rect=facecam_rect,
            source_w=source_w,
            source_h=source_h,
        )

    return []
