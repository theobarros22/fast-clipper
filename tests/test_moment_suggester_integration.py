"""
Testes de integração do MomentSuggester com o léxico de exclamações (H3)
e os pesos aprendidos pelas aprovações do piloto (S3).
"""

from __future__ import annotations

from pathlib import Path

from fastclipper.signals.learning import extract_signal_features, save_weights
from fastclipper.signals.models import SignalEvent, SignalType
from fastclipper.signals.moment_suggester import MomentSuggester


def _palavras_exclamacao(base_t: float):
    return [
        {"word": "meu", "start_s": base_t, "end_s": base_t + 0.3},
        {"word": "deus!", "start_s": base_t + 0.35, "end_s": base_t + 0.8},
        {"word": "caraca!", "start_s": base_t + 1.0, "end_s": base_t + 1.5},
        {"word": "let's", "start_s": base_t + 1.6, "end_s": base_t + 1.9},
        {"word": "go!", "start_s": base_t + 1.95, "end_s": base_t + 2.4},
    ]


def test_exclamacoes_h3_geram_candidato_e_signals_breakdown(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FASTCLIPPER_DATA_DIR", str(tmp_path))

    sug = MomentSuggester()
    # Simula vídeo sem picos de áudio relevantes
    monkeypatch.setattr(sug.audio_detector, "analyze_audio", lambda _p: [])

    words = _palavras_exclamacao(40.0)
    res = sug.suggest(
        video_path=tmp_path / "fake.mp4",
        duration_s=120.0,
        words=words,
        target_duration_s=12.0,
        top_k=3,
    )
    assert len(res) >= 1
    top = res[0]
    assert "exclamações:" in top["reason"]
    assert "signals_breakdown" in top
    bd = top["signals_breakdown"]
    assert bd["transcription"]["intensity"] > 0.4
    assert bd["audio"]["intensity"] == 0.0

    # extract_signal_features da S3 consome diretamente o signals_breakdown retornado
    feats = extract_signal_features(top)
    assert feats["transcription"] == bd["transcription"]["intensity"]
    assert feats["audio"] == bd["audio"]["intensity"]


def test_pesos_aprendidos_s3_alteram_ranqueamento_no_suggester(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FASTCLIPPER_DATA_DIR", str(tmp_path))

    # Momento A (t=20s): pico forte de áudio, sem exclamação
    # Momento B (t=90s): sem pico de áudio, várias exclamações fortes
    audio_peak = SignalEvent(
        signal_type=SignalType.AUDIO_PEAK,
        timestamp_s=20.0,
        intensity=3.6,
        label="pico_forte",
    )
    words = _palavras_exclamacao(90.0)

    sug = MomentSuggester()
    monkeypatch.setattr(sug.audio_detector, "analyze_audio", lambda _p: [audio_peak])

    # 1. Pesos aprendidos favorecendo ÁUDIO -> Momento A (perto de 20s) vence
    save_weights({
        "n": 40,
        "alpha": 0.66,
        "weights": {"audio": 0.85, "chat": 0.05, "transcription": 0.05, "visual": 0.05},
    })
    res_audio = sug.suggest(
        video_path=tmp_path / "fake.mp4",
        duration_s=120.0,
        words=words,
        target_duration_s=12.0,
        top_k=2,
    )
    assert len(res_audio) == 2
    assert res_audio[0]["inicio_s"] < 40.0  # Momento A no topo
    assert res_audio[0]["signals_breakdown"]["audio"]["weight"] == 0.85

    # 2. Pesos aprendidos favorecendo TRANSCRIÇÃO -> Momento B (perto de 90s) vence
    save_weights({
        "n": 40,
        "alpha": 0.66,
        "weights": {"audio": 0.05, "chat": 0.05, "transcription": 0.85, "visual": 0.05},
    })
    res_trans = sug.suggest(
        video_path=tmp_path / "fake.mp4",
        duration_s=120.0,
        words=words,
        target_duration_s=12.0,
        top_k=2,
    )
    assert len(res_trans) == 2
    assert res_trans[0]["inicio_s"] > 70.0  # Momento B no topo
    assert res_trans[0]["signals_breakdown"]["transcription"]["weight"] == 0.85
