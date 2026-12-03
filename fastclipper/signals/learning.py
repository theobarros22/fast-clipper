"""
Aprendizado de pesos dos sinais multimodais a partir das aprovações do Piloto Automático.

Ideia original inspirada no projeto NeonClipping
(https://github.com/iamajmeena/neonclipping, licença MIT, arquivo `learn.py`):
ajustar os pesos dos sinais pelas avaliações do usuário usando regressão ridge
puxada para os pesos padrão. Implementação original reescrita no padrão do Fast Clipper.
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from fastclipper.signals.models import SignalWeights

logger = logging.getLogger(__name__)

SIGNAL_KEYS: Tuple[str, ...] = ("audio", "chat", "transcription", "visual")

MIN_SAMPLES = 12
MIN_PER_LABEL = 3
MAX_ALPHA = 0.8
ALPHA_SCALE_N = 60.0
DEFAULT_LAMBDA = 1.0

APPROVED_STATUSES = frozenset({"aprovado", "agendado"})
REJECTED_STATUSES = frozenset({"rejeitado"})

_AUDIO_Z_RE = re.compile(r"z\s*=\s*([0-9]+(?:[.,][0-9]+)?)", re.IGNORECASE)


def default_weights_dict(padrao: Optional[SignalWeights] = None) -> Dict[str, float]:
    """Converte `SignalWeights` em dicionário normalizado com soma 1."""
    base = padrao or SignalWeights()
    raw = np.array(
        [
            max(0.0, float(base.audio_weight)),
            max(0.0, float(base.chat_weight)),
            max(0.0, float(base.transcription_weight)),
            max(0.0, float(base.visual_weight)),
        ],
        dtype=np.float64,
    )
    total = float(raw.sum())
    if total <= 0.0:
        raw = np.full(len(SIGNAL_KEYS), 1.0 / len(SIGNAL_KEYS), dtype=np.float64)
    else:
        raw = raw / total
    return {k: round(float(v), 6) for k, v in zip(SIGNAL_KEYS, raw)}


def extract_signal_features(moment: Dict[str, Any]) -> Dict[str, float]:
    """Extrai as intensidades (áudio, chat, transcrição e visual) de uma sugestão.

    Aceita tanto o formato estruturado de `CandidateSuggestion.signals_breakdown`
    (`MultimodalSignalAggregator`) quanto o dicionário retornado por `MomentSuggester.suggest`.
    """
    if not isinstance(moment, dict):
        return {k: 0.0 for k in SIGNAL_KEYS}

    breakdown = moment.get("signals_breakdown")
    if isinstance(breakdown, dict):
        feats: Dict[str, float] = {}
        for k in SIGNAL_KEYS:
            val = breakdown.get(k, 0.0)
            if isinstance(val, dict):
                val = val.get("intensity", 0.0)
            feats[k] = _safe_float(val)
        return feats

    existing = moment.get("features")
    if isinstance(existing, dict):
        return {k: _safe_float(existing.get(k, 0.0)) for k in SIGNAL_KEYS}

    reason = str(moment.get("reason") or "")
    audio = 0.0
    match = _AUDIO_Z_RE.search(reason)
    if match:
        z_val = _safe_float(match.group(1).replace(",", "."))
        audio = min(1.0, max(0.0, z_val / 4.0))

    keywords = moment.get("keywords") or []
    transcription = min(1.0, len(keywords) * 0.35) if isinstance(keywords, list) else 0.0

    visual = 1.0 if (moment.get("face_priority_matched") or "rosto" in reason.lower()) else 0.0

    return {
        "audio": round(audio, 6),
        "chat": 0.0,
        "transcription": round(transcription, 6),
        "visual": round(visual, 6),
    }


def status_to_label(status: Any) -> Optional[int]:
    """Converte status ou rótulo para 1 (aprovado/agendado), 0 (rejeitado) ou None (ignorar)."""
    if isinstance(status, bool):
        return 1 if status else 0
    if isinstance(status, (int, float)) and status in (0, 1):
        return int(status)
    if isinstance(status, str):
        norm = status.strip().lower()
        if norm in APPROVED_STATUSES:
            return 1
        if norm in REJECTED_STATUSES:
            return 0
    return None


def fit_weights(
    amostras: Iterable[Any],
    padrao: Optional[SignalWeights] = None,
    lam: float = DEFAULT_LAMBDA,
) -> Dict[str, Any]:
    """Ajusta os pesos dos sinais via regressão ridge puxada para os pesos padrão.

    Regras:
    - Menos de 12 amostras válidas ou menos de 3 de algum rótulo (0 ou 1): devolve o padrão.
    - Regularização ridge centrada no vetor de pesos padrão `w0`:
      min_w ||X w - y||^2 + lam * ||w - w0||^2
    - Pesos negativos são zerados e o vetor é normalizado para somar 1.
    - Mistura final com o padrão: `alpha = min(0.8, n / 60)`.
    """
    base_dict = default_weights_dict(padrao)
    w0 = np.array([base_dict[k] for k in SIGNAL_KEYS], dtype=np.float64)
    w0 = w0 / float(w0.sum())

    xs: List[List[float]] = []
    ys: List[float] = []

    for item in amostras or []:
        parsed = _parse_sample(item)
        if parsed is None:
            continue
        vec, label = parsed
        xs.append(vec)
        ys.append(float(label))

    n = len(ys)
    n_pos = int(sum(1 for y in ys if y >= 0.5))
    n_neg = n - n_pos
    now_iso = datetime.now(timezone.utc).isoformat()

    if n < MIN_SAMPLES or n_pos < MIN_PER_LABEL or n_neg < MIN_PER_LABEL:
        return {
            "weights": base_dict,
            "n": n,
            "alpha": 0.0,
            "updated_at": now_iso,
        }

    X = np.asarray(xs, dtype=np.float64)
    y = np.asarray(ys, dtype=np.float64)
    reg = max(1e-6, float(lam))
    dim = len(SIGNAL_KEYS)

    # Sistema normal da regressão ridge puxada para w0:
    # (X^T X + lam * I) w = X^T y + lam * w0
    lhs = X.T @ X + reg * np.eye(dim, dtype=np.float64)
    rhs = X.T @ y + reg * w0
    try:
        w_raw = np.linalg.solve(lhs, rhs)
    except np.linalg.LinAlgError:
        w_raw = np.linalg.lstsq(lhs, rhs, rcond=None)[0]

    w_clipped = np.maximum(w_raw, 0.0)
    total = float(w_clipped.sum())
    if total <= 0.0 or not np.isfinite(total):
        w_norm = w0.copy()
    else:
        w_norm = w_clipped / total

    alpha = round(min(MAX_ALPHA, n / ALPHA_SCALE_N), 6)
    w_blended = alpha * w_norm + (1.0 - alpha) * w0
    w_blended = np.maximum(w_blended, 0.0)
    w_blended = w_blended / float(w_blended.sum())

    weights_out = {k: float(v) for k, v in zip(SIGNAL_KEYS, w_blended)}
    return {
        "weights": weights_out,
        "n": n,
        "alpha": alpha,
        "updated_at": now_iso,
    }


def weights_path() -> Path:
    """Retorna o caminho de `data/autopilot/weights.json` respeitando `FASTCLIPPER_DATA_DIR`."""
    root = Path(__file__).resolve().parents[2]
    data_dir = Path(os.environ.get("FASTCLIPPER_DATA_DIR", str(root / "data"))).resolve()
    return data_dir / "autopilot" / "weights.json"


def save_weights(payload: Dict[str, Any], path: Optional[Path] = None) -> Path:
    """Grava os pesos aprendidos em JSON de forma atômica."""
    target = Path(path) if path is not None else weights_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "n": int(payload.get("n", 0)),
        "alpha": float(payload.get("alpha", 0.0)),
        "updated_at": str(payload.get("updated_at") or datetime.now(timezone.utc).isoformat()),
        "weights": dict(payload.get("weights") or default_weights_dict()),
    }
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return target


def load_weights(
    padrao: Optional[SignalWeights] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Lê `weights.json`. Se ausente ou corrompido, devolve os pesos padrão sem exceção."""
    base_dict = default_weights_dict(padrao)
    fallback = {
        "weights": base_dict,
        "n": 0,
        "alpha": 0.0,
        "updated_at": None,
    }
    target = Path(path) if path is not None else weights_path()
    if not target.is_file():
        return fallback
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return fallback
        weights_raw = raw.get("weights")
        if not isinstance(weights_raw, dict):
            return fallback
        vec = np.array([float(weights_raw[k]) for k in SIGNAL_KEYS], dtype=np.float64)
        if not np.all(np.isfinite(vec)) or np.any(vec < 0.0) or float(vec.sum()) <= 0.0:
            return fallback
        vec = vec / float(vec.sum())
        n_val = int(raw.get("n", 0))
        alpha_val = float(raw.get("alpha", 0.0))
        if n_val < 0 or not np.isfinite(alpha_val) or alpha_val < 0.0 or alpha_val > 1.0:
            return fallback
        return {
            "weights": {k: float(v) for k, v in zip(SIGNAL_KEYS, vec)},
            "n": n_val,
            "alpha": alpha_val,
            "updated_at": raw.get("updated_at"),
        }
    except Exception as exc:
        logger.warning("Arquivo de pesos inválido (%s); usando pesos padrão: %s", target, exc)
        return fallback


def recompute_and_save_weights(
    amostras: Iterable[Any],
    padrao: Optional[SignalWeights] = None,
    path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Recalcula os pesos a partir das amostras rotuladas e salva em `weights.json`."""
    result = fit_weights(amostras, padrao=padrao)
    save_weights(result, path=path)
    return result


def _parse_sample(item: Any) -> Optional[Tuple[List[float], int]]:
    feats_dict: Optional[Dict[str, Any]] = None
    label: Optional[int] = None

    if isinstance(item, (tuple, list)) and len(item) == 2:
        raw_feats, raw_label = item
        if isinstance(raw_feats, dict):
            feats_dict = raw_feats
        label = status_to_label(raw_label)
    elif isinstance(item, dict):
        if "label" in item:
            label = status_to_label(item.get("label"))
        elif "status" in item:
            label = status_to_label(item.get("status"))
        if isinstance(item.get("features"), dict):
            feats_dict = item["features"]
        elif any(k in item for k in SIGNAL_KEYS):
            feats_dict = item

    if feats_dict is None or label is None:
        return None

    vec = [_safe_float(feats_dict.get(k, 0.0)) for k in SIGNAL_KEYS]
    return vec, label


def _safe_float(val: Any) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return 0.0
    return num if np.isfinite(num) else 0.0
