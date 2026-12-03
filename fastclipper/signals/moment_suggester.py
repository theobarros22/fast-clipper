"""
Sugestor e rankeador explicável de momentos para clipping (Sprint 3).

Combina:
1. Energia de áudio real extraída via FFmpeg (astats RMS por janela)
2. Palavras-chave e emoção a partir dos timestamps da transcrição Whisper
3. Alinhamento estrito de fronteiras (SentenceBoundarySnapper) para nunca cortar no meio de uma palavra
4. Deduplicação temporal para evitar sugestões redundantes
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastclipper.signals.audio_analyzer import AudioPeakDetector
from fastclipper.signals.boundaries import SentenceBoundarySnapper, SubtitleRow
from fastclipper.signals.exclamations import phrase_hits, window_score
from fastclipper.signals.learning import default_weights_dict, load_weights
from fastclipper.signals.models import GamingEditorialProfile, SignalWeights
from fastclipper.subtitles.models import WordTiming

logger = logging.getLogger(__name__)


def words_to_subtitle_rows(words: List[Dict[str, Any]], pause_threshold_s: float = 0.6) -> List[SubtitleRow]:
    """Agrupa palavras do Whisper em linhas/frases contínuas para snap de fronteira."""
    if not words:
        return []

    rows: List[SubtitleRow] = []
    buf: List[Dict[str, Any]] = []

    for w in words:
        if not buf:
            buf.append(w)
            continue
        gap = float(w["start_s"]) - float(buf[-1]["end_s"])
        prev_txt = str(buf[-1]["word"])
        ends_sentence = bool(re.search(r"[.?!…]\s*$", prev_txt))
        if gap > pause_threshold_s or ends_sentence or len(buf) >= 12:
            rows.append(
                SubtitleRow(
                    start_s=float(buf[0]["start_s"]),
                    end_s=float(buf[-1]["end_s"]),
                    text=" ".join(str(x["word"]).strip() for x in buf),
                )
            )
            buf = [w]
        else:
            buf.append(w)

    if buf:
        rows.append(
            SubtitleRow(
                start_s=float(buf[0]["start_s"]),
                end_s=float(buf[-1]["end_s"]),
                text=" ".join(str(x["word"]).strip() for x in buf),
            )
        )
    return rows


def snap_bounds_to_words(
    words: List[Dict[str, Any]],
    raw_start: float,
    raw_end: float,
    total_duration_s: float,
) -> Tuple[float, float]:
    """Garante que o corte comece no início de uma palavra e termine no fim de outra."""
    if not words:
        return max(0.0, round(raw_start, 2)), min(total_duration_s, round(raw_end, 2))

    # Recua ou avança até a palavra mais próxima para não mutilar fala
    start_candidates = [w for w in words if float(w["end_s"]) >= raw_start]
    end_candidates = [w for w in words if float(w["start_s"]) <= raw_end]

    snapped_start = float(start_candidates[0]["start_s"]) if start_candidates else raw_start
    snapped_end = float(end_candidates[-1]["end_s"]) if end_candidates else raw_end

    snapped_start = max(0.0, min(snapped_start, raw_start))
    snapped_end = min(total_duration_s, max(snapped_end, raw_end))

    if snapped_end <= snapped_start:
        return max(0.0, round(raw_start, 2)), min(total_duration_s, round(raw_end, 2))
    return round(snapped_start, 2), round(snapped_end, 2)


class MomentSuggester:
    """Gera sugestões ranqueadas e explicáveis de clipes a partir de vídeo e transcrição."""

    def __init__(
        self,
        profile: Optional[GamingEditorialProfile] = None,
        ffmpeg_bin: Optional[str] = None,
    ):
        self.profile = profile or GamingEditorialProfile()
        self.ffmpeg_bin = ffmpeg_bin or shutil.which("ffmpeg") or "ffmpeg"
        self.audio_detector = AudioPeakDetector(zscore_threshold=1.5)
        self.snapper = SentenceBoundarySnapper()

    def suggest(
        self,
        video_path: str | Path,
        duration_s: float,
        words: Optional[List[Dict[str, Any]]] = None,
        target_duration_s: float = 25.0,
        top_k: int = 5,
        target_face_embedding: Optional[List[float]] = None,
        boost_by_face: bool = False,
        use_learned_weights: bool = True,
        weights_override: Optional[Dict[str, float]] = None,
    ) -> List[Dict[str, Any]]:
        """Retorna top_k sugestões com pontuação, justificativa, signals_breakdown e limites alinhados a frases."""
        if top_k < 1 or target_duration_s < 1.0:
            raise ValueError("top_k deve ser >= 1 e target_duration_s deve ser >= 1.0.")

        self.last_warning: Optional[str] = None
        words = words or []
        total_dur = max(1.0, float(duration_s))
        half_win = max(2.0, target_duration_s / 2.0)

        # 0. Pesos dos sinais (aprendidos via S3 ou padrão)
        base_weights = default_weights_dict(SignalWeights())
        if isinstance(weights_override, dict):
            active_weights = {
                k: max(0.0, float(weights_override.get(k, base_weights[k])))
                for k in ("audio", "chat", "transcription", "visual")
            }
        elif use_learned_weights:
            loaded = load_weights(SignalWeights())
            active_weights = dict(loaded.get("weights") or base_weights)
        else:
            active_weights = dict(base_weights)

        w_audio = float(active_weights.get("audio", base_weights["audio"]))
        w_chat = float(active_weights.get("chat", base_weights["chat"]))
        w_trans = float(active_weights.get("transcription", base_weights["transcription"]))
        w_visual = float(active_weights.get("visual", base_weights["visual"]))
        vod_pair_sum = w_audio + w_trans
        if vod_pair_sum > 0.0:
            w_audio_eff = w_audio / vod_pair_sum
            w_trans_eff = w_trans / vod_pair_sum
        else:
            w_audio_eff, w_trans_eff = 0.55, 0.45

        # 1. Sinais de áudio (quando vídeo tiver faixa de áudio)
        try:
            audio_peaks = self.audio_detector.analyze_audio(video_path)
        except Exception as exc:
            audio_peaks = []
            self.last_warning = f"Análise de áudio indisponível ({exc}); usando janelas editoriais."

        # 2. Sinais da transcrição (palavras-chave editoriais + léxico de exclamações H3)
        rows = words_to_subtitle_rows(words)
        word_timings: List[WordTiming] = []
        for w in words:
            try:
                word_timings.append(
                    WordTiming(
                        word=str(w.get("word", "")),
                        start_s=float(w.get("start_s", 0.0)),
                        end_s=float(w.get("end_s", 0.0)),
                    )
                )
            except (TypeError, ValueError):
                continue

        all_excl_hits = phrase_hits(word_timings) if word_timings else []

        kw_set = {
            k.lower()
            for k in (self.profile.game_event_keywords + self.profile.creator_reaction_keywords)
        } | {"insano", "clipe", "incrível"}
        raw_events: List[Dict[str, Any]] = []

        for pk in audio_peaks:
            raw_events.append({
                "center_s": pk.timestamp_s,
                "audio_z": float(pk.intensity),
                "kw_hits": [],
            })

        for row in rows:
            lower = row.text.lower()
            hits = [kw for kw in kw_set if re.search(rf"\b{re.escape(kw)}\b", lower)]
            if hits or "!" in row.text or "?" in row.text:
                raw_events.append({
                    "center_s": (row.start_s + row.end_s) / 2.0,
                    "audio_z": 0.0,
                    "kw_hits": hits,
                })

        for ex_start, ex_end, ex_text, _peso in all_excl_hits:
            raw_events.append({
                "center_s": (ex_start + ex_end) / 2.0,
                "audio_z": 0.0,
                "kw_hits": [ex_text],
            })

        # Fallback determinístico para vídeos curtos/sem picos óbvios: amostra janelas uniformes
        if not raw_events:
            step = max(target_duration_s, total_dur / max(1, top_k))
            t = half_win if total_dur > target_duration_s else total_dur / 2.0
            while t <= total_dur:
                raw_events.append({"center_s": t, "audio_z": 0.5, "kw_hits": []})
                t += step

        # 3. Pontua, aplica snap de frase/palavra e deduplica sobreposições
        scored: List[Dict[str, Any]] = []
        for ev in raw_events:
            c = float(ev["center_s"])
            raw_start = max(0.0, c - half_win)
            raw_end = min(total_dur, c + half_win)
            if raw_end - raw_start < min(3.0, total_dur):
                raw_start = 0.0
                raw_end = min(total_dur, target_duration_s)

            if rows:
                snapped_s, snapped_e = self.snapper.snap_boundaries(rows, raw_start, raw_end)
                inicio_s, fim_s = snap_bounds_to_words(words, snapped_s, snapped_e, total_dur)
            else:
                inicio_s, fim_s = round(raw_start, 2), round(raw_end, 2)

            # Reúne palavras dentro da janela para preview
            snippet_words = [
                str(w["word"]).strip()
                for w in words
                if float(w["end_s"]) >= inicio_s and float(w["start_s"]) <= fim_s
            ]
            # Soma energia de áudio próxima
            near_audio = max(
                [float(p.intensity) for p in audio_peaks if inicio_s <= p.timestamp_s <= fim_s] or [ev["audio_z"]]
            )
            kw_score = min(1.0, len(ev["kw_hits"]) * 0.35)
            excl_score = window_score(word_timings, inicio_s, fim_s) if word_timings else 0.0
            win_excl_labels = [
                txt for ex_s, ex_e, txt, _ in all_excl_hits if ex_e >= inicio_s and ex_s <= fim_s
            ]
            trans_score = min(1.0, max(kw_score, excl_score, 0.6 * kw_score + 0.6 * excl_score))
            audio_score = min(1.0, near_audio / 4.0)
            final_score = round(min(1.0, w_audio_eff * audio_score + w_trans_eff * trans_score + 0.15), 3)

            reasons: List[str] = []
            if near_audio >= 1.5:
                reasons.append(f"pico de áudio (z={near_audio:.1f})")
            if win_excl_labels:
                unicas = list(dict.fromkeys(win_excl_labels))[:3]
                reasons.append(f"exclamações: {', '.join(unicas)}")
            elif ev["kw_hits"]:
                reasons.append(f"palavras-chave: {', '.join(ev['kw_hits'][:3])}")
            if not reasons:
                reasons.append("janela editorial padrão")

            scored.append({
                "inicio_s": inicio_s,
                "fim_s": fim_s,
                "duration_s": round(fim_s - inicio_s, 2),
                "score": final_score,
                "keywords": list(dict.fromkeys((ev["kw_hits"] or []) + win_excl_labels)),
                "reason": " + ".join(reasons),
                "preview_text": " ".join(snippet_words[:24]),
                "signals_breakdown": {
                    "audio": {"intensity": round(audio_score, 4), "weight": round(w_audio, 4)},
                    "chat": {"intensity": 0.0, "weight": round(w_chat, 4)},
                    "transcription": {"intensity": round(trans_score, 4), "weight": round(w_trans, 4)},
                    "visual": {"intensity": 0.0, "weight": round(w_visual, 4)},
                },
            })

        # Ordena por maior score e remove sobreposições > 50%
        scored.sort(key=lambda x: x["score"], reverse=True)
        selected: List[Dict[str, Any]] = []
        pool_limit = max(top_k * 2, top_k + 3) if (boost_by_face or target_face_embedding) else top_k
        for cand in scored:
            overlaps = False
            for kept in selected:
                inter = max(0.0, min(cand["fim_s"], kept["fim_s"]) - max(cand["inicio_s"], kept["inicio_s"]))
                min_len = max(0.1, min(cand["duration_s"], kept["duration_s"]))
                if inter / min_len >= 0.5:
                    overlaps = True
                    break
            if not overlaps:
                selected.append(cand)
            if len(selected) >= pool_limit:
                break

        if (boost_by_face or target_face_embedding) and selected:
            try:
                from fastclipper.layouts.facecam_detector import FacecamDetector

                detector = FacecamDetector()
                for cand in selected:
                    mid_t = (float(cand["inicio_s"]) + float(cand["fim_s"])) / 2.0
                    f_res = detector.score_clip_face_priority(
                        video_path=video_path,
                        timestamp_s=mid_t,
                        target_embedding=target_face_embedding,
                    )
                    boost = float(f_res.get("boost") or 0.0)
                    if boost > 0.0:
                        vis_scale = (w_visual / max(1e-6, base_weights["visual"]))
                        scaled_boost = boost * min(2.0, max(0.25, vis_scale))
                        cand["score"] = round(min(1.0, float(cand["score"]) + scaled_boost), 3)
                        cand["face_priority_matched"] = bool(f_res.get("priority_matched"))
                        if isinstance(cand.get("signals_breakdown"), dict) and "visual" in cand["signals_breakdown"]:
                            cand["signals_breakdown"]["visual"]["intensity"] = round(min(1.0, boost * 4.0), 4)
                        if f_res.get("reason"):
                            cand["reason"] = f"{cand['reason']} + {f_res['reason']}"
                selected.sort(key=lambda x: x["score"], reverse=True)
            except Exception:
                pass

        return selected[:top_k]
