"""
Testes unitários e de API para o aprendizado de pesos do Piloto Automático (S3).
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app
from fastclipper.autopilot.state import AutopilotState
from fastclipper.signals.learning import (
    SIGNAL_KEYS,
    default_weights_dict,
    extract_signal_features,
    fit_weights,
    load_weights,
    recompute_and_save_weights,
    weights_path,
)
from fastclipper.signals.models import SignalWeights


def test_abaixo_do_minimo_devolve_padrao():
    padrao = SignalWeights()
    esperado = default_weights_dict(padrao)

    # Menos de 12 amostras (11 amostras balanceadas)
    amostras_poucas = [
        ({"audio": 0.9, "chat": 0.1, "transcription": 0.1, "visual": 0.1}, "aprovado")
        for _ in range(6)
    ] + [
        ({"audio": 0.1, "chat": 0.9, "transcription": 0.9, "visual": 0.9}, "rejeitado")
        for _ in range(5)
    ]
    res_poucas = fit_weights(amostras_poucas, padrao)
    assert res_poucas["weights"] == esperado
    assert res_poucas["n"] == 11
    assert res_poucas["alpha"] == 0.0

    # Mais de 12 amostras, porém menos de 3 rejeitados (apenas 2)
    amostras_desbalanceadas = [
        ({"audio": 0.9, "chat": 0.1, "transcription": 0.1, "visual": 0.1}, "aprovado")
        for _ in range(12)
    ] + [
        ({"audio": 0.1, "chat": 0.9, "transcription": 0.9, "visual": 0.9}, "rejeitado")
        for _ in range(2)
    ]
    res_desbal = fit_weights(amostras_desbalanceadas, padrao)
    assert res_desbal["weights"] == esperado
    assert res_desbal["alpha"] == 0.0

    # Status pendente e falhou são ignorados
    amostras_ignoradas = [
        ({"audio": 0.9, "chat": 0.1, "transcription": 0.1, "visual": 0.1}, "pendente")
        for _ in range(10)
    ] + [
        ({"audio": 0.1, "chat": 0.9, "transcription": 0.9, "visual": 0.9}, "falhou")
        for _ in range(10)
    ]
    res_ign = fit_weights(amostras_ignoradas, padrao)
    assert res_ign["n"] == 0
    assert res_ign["weights"] == esperado


def test_dados_sinteticos_audio_separa_aprovado_de_rejeitado():
    padrao = SignalWeights()
    amostras = []
    for i in range(15):
        # Aprovado / agendado tem áudio alto; demais sinais iguais aos rejeitados
        status = "aprovado" if i % 2 == 0 else "agendado"
        amostras.append(
            ({"audio": 0.9, "chat": 0.4, "transcription": 0.4, "visual": 0.4}, status)
        )
    for _ in range(15):
        amostras.append(
            ({"audio": 0.05, "chat": 0.4, "transcription": 0.4, "visual": 0.4}, "rejeitado")
        )

    res = fit_weights(amostras, padrao)
    assert res["n"] == 30
    assert res["weights"]["audio"] > padrao.audio_weight


def test_pesos_nao_negativos_e_soma_um():
    padrao = SignalWeights()
    amostras = [
        ({"audio": 1.0, "chat": 0.0, "transcription": 0.8, "visual": 0.0}, 1)
        for _ in range(12)
    ] + [
        ({"audio": 0.0, "chat": 1.0, "transcription": 0.0, "visual": 1.0}, 0)
        for _ in range(12)
    ]
    res = fit_weights(amostras, padrao)
    pesos = res["weights"]
    assert set(pesos.keys()) == set(SIGNAL_KEYS)
    assert all(v >= 0.0 for v in pesos.values())
    assert abs(sum(pesos.values()) - 1.0) <= 1e-6


def test_alpha_cresce_com_n_e_para_em_0_8():
    padrao = SignalWeights()

    def _gerar(total: int):
        metade = total // 2
        return [
            ({"audio": 0.9, "chat": 0.2, "transcription": 0.2, "visual": 0.2}, 1)
            for _ in range(metade)
        ] + [
            ({"audio": 0.1, "chat": 0.2, "transcription": 0.2, "visual": 0.2}, 0)
            for _ in range(total - metade)
        ]

    a12 = fit_weights(_gerar(12), padrao)["alpha"]
    a30 = fit_weights(_gerar(30), padrao)["alpha"]
    a48 = fit_weights(_gerar(48), padrao)["alpha"]
    a60 = fit_weights(_gerar(60), padrao)["alpha"]
    a120 = fit_weights(_gerar(120), padrao)["alpha"]

    assert a12 < a30 < a48
    assert a12 == pytest.approx(12 / 60, abs=1e-6)
    assert a30 == pytest.approx(30 / 60, abs=1e-6)
    assert a48 == pytest.approx(0.8, abs=1e-6)
    assert a60 == pytest.approx(0.8, abs=1e-6)
    assert a120 == pytest.approx(0.8, abs=1e-6)


def test_migracao_banco_antigo_sem_coluna_features(tmp_path: Path):
    db_path = tmp_path / "autopilot_antigo.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.executescript(
            """
            CREATE TABLE seen_videos (
                video_key TEXT PRIMARY KEY,
                source_name TEXT,
                url TEXT,
                title TEXT,
                status TEXT NOT NULL,
                detail TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            CREATE TABLE candidates (
                candidate_id TEXT PRIMARY KEY,
                video_key TEXT NOT NULL,
                source_name TEXT,
                source_url TEXT,
                clip_path TEXT NOT NULL,
                package_zip TEXT,
                inicio_s REAL,
                fim_s REAL,
                score REAL,
                reason TEXT,
                hook TEXT,
                caption TEXT,
                hashtags TEXT,
                status TEXT NOT NULL DEFAULT 'pendente',
                publish_log TEXT,
                created_at REAL NOT NULL,
                updated_at REAL NOT NULL
            );
            INSERT INTO candidates (
                candidate_id, video_key, source_name, clip_path, score,
                hashtags, status, created_at, updated_at
            ) VALUES (
                'cand_legado_1', 'yt:old', 'Canal Antigo', 'clip.mp4', 0.85,
                '["#gta"]', 'aprovado', 1000.0, 1000.0
            );
            """
        )

    # Abre com AutopilotState: deve migrar sem perder a linha antiga
    state = AutopilotState(db_path)
    with sqlite3.connect(str(db_path)) as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(candidates)").fetchall()}
    assert "features" in cols

    antigo = state.get_candidate("cand_legado_1")
    assert antigo is not None
    assert antigo["source_name"] == "Canal Antigo"
    assert antigo["status"] == "aprovado"
    assert antigo["features"] is None

    # Novo candidato com features grava e lê normalmente
    novo = state.add_candidate(
        video_key="yt:new",
        source_name="Canal Novo",
        clip_path="novo.mp4",
        score=0.9,
        features={"audio": 0.8, "chat": 0.2, "transcription": 0.5, "visual": 0.1},
    )
    assert novo["features"] == {"audio": 0.8, "chat": 0.2, "transcription": 0.5, "visual": 0.1}


def test_weights_json_corrompido_devolve_padrao_sem_excecao(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FASTCLIPPER_DATA_DIR", str(tmp_path))
    target = weights_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("{json quebrado!!!", encoding="utf-8")

    padrao = SignalWeights()
    loaded = load_weights(padrao)
    assert loaded["weights"] == default_weights_dict(padrao)
    assert loaded["n"] == 0
    assert loaded["alpha"] == 0.0

    # Também lida com JSON estruturalmente válido, mas com pesos negativos
    target.write_text(
        json.dumps({"n": 20, "alpha": 0.3, "weights": {"audio": -1, "chat": 0, "transcription": 0, "visual": 0}}),
        encoding="utf-8",
    )
    loaded_neg = load_weights(padrao)
    assert loaded_neg["weights"] == default_weights_dict(padrao)


def test_endpoint_autopilot_weights_devolve_quatro_chaves(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("FASTCLIPPER_DATA_DIR", str(tmp_path))
    tc = TestClient(app)

    # Sem arquivo ainda: retorna padrão com as 4 chaves
    resp = tc.get("/api/v1/autopilot/weights")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body.keys()) == {"padrao", "aprendido", "n", "alpha"}
    assert body["n"] == 0
    assert body["alpha"] == 0.0
    assert body["aprendido"] == body["padrao"]

    # Após salvar pesos aprendidos, o endpoint reflete os novos valores
    amostras = [
        ({"audio": 0.9, "chat": 0.3, "transcription": 0.3, "visual": 0.3}, "aprovado")
        for _ in range(10)
    ] + [
        ({"audio": 0.1, "chat": 0.3, "transcription": 0.3, "visual": 0.3}, "rejeitado")
        for _ in range(10)
    ]
    recompute_and_save_weights(amostras)

    resp2 = tc.get("/api/v1/autopilot/weights")
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert set(body2.keys()) == {"padrao", "aprendido", "n", "alpha"}
    assert body2["n"] == 20
    assert body2["alpha"] == pytest.approx(20 / 60, abs=1e-6)
    assert body2["aprendido"]["audio"] > body2["padrao"]["audio"]


def test_extract_signal_features_formatos():
    # Formato CandidateSuggestion / MultimodalSignalAggregator
    f1 = extract_signal_features(
        {
            "signals_breakdown": {
                "audio": {"intensity": 0.9, "weighted_score": 0.315},
                "chat": {"intensity": 0.5, "weighted_score": 0.15},
                "transcription": {"intensity": 0.7, "weighted_score": 0.175},
                "visual": {"intensity": 0.2, "weighted_score": 0.02},
            }
        }
    )
    assert f1 == {"audio": 0.9, "chat": 0.5, "transcription": 0.7, "visual": 0.2}

    # Formato MomentSuggester atual
    f2 = extract_signal_features(
        {
            "reason": "pico de áudio (z=3.2) + palavras-chave: gol, caraca",
            "keywords": ["gol", "caraca"],
            "face_priority_matched": True,
        }
    )
    assert f2["audio"] == pytest.approx(0.8, abs=1e-6)
    assert f2["chat"] == 0.0
    assert f2["transcription"] == pytest.approx(0.7, abs=1e-6)
    assert f2["visual"] == 1.0
