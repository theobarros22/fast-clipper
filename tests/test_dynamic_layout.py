"""
Testes de troca dinâmica de layout por cena (Stacked <-> Solo) e presets de canal.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app
from fastclipper.layouts.config import (
    ChannelLayoutConfig,
    LayoutConfigStore,
    LayoutMode,
    Rectangle,
    sanitize_channel_id,
)
from fastclipper.layouts.engine import LayoutEngine
from fastclipper.layouts.scene_detector import (
    SceneCut,
    SceneDetector,
    SceneLayoutSegment,
    classify_scene_mode,
)
from fastclipper.rendering.encoder import HardwareEncoderManager
from fastclipper.rendering.render_core import render_vertical_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC = ROOT / "tests" / "fixtures" / "synthetic" / "sintetico_gameplay_facecam.mp4"


def test_layout_config_store_crud_e_sanitizacao(tmp_path: Path):
    store = LayoutConfigStore(tmp_path / "layouts")

    cfg1 = ChannelLayoutConfig(
        channel_id="../Streamer Top!",
        layout_name="Gameplay GTA",
        mode=LayoutMode.STACKED,
        facecam_rect=Rectangle(40, 40, 320, 240),
        hud_protected_zones=[Rectangle(20, 820, 300, 220)],
    )
    saved1 = store.save_config(cfg1)
    assert saved1.channel_id == "Streamer_Top"
    assert saved1.version == 1

    # Segunda gravação incrementa versão
    saved2 = store.save_config(
        ChannelLayoutConfig(
            channel_id="Streamer Top!",
            layout_name="Gameplay GTA v2",
            mode=LayoutMode.STACKED,
            facecam_rect=Rectangle(50, 50, 340, 260),
        )
    )
    assert saved2.version == 2
    assert store.list_versions("Streamer Top!") == [1, 2]

    all_channels = store.list_channels()
    assert len(all_channels) == 1
    assert all_channels[0].layout_name == "Gameplay GTA v2"

    assert store.delete_channel("Streamer Top!") is True
    assert store.list_channels() == []
    assert store.get_config("Streamer Top!") is None

    with pytest.raises(ValueError):
        sanitize_channel_id("../../../")


def test_classify_scene_mode_gameplay_vs_just_chatting():
    facecam = Rectangle(40, 40, 320, 240)

    # 1. Rosto dentro da facecam de canto -> STACKED
    faces_corner = [
        {"bbox": {"x": 120, "y": 80, "w": 110, "h": 130}, "center_x_ratio": 0.09, "area_ratio": 0.007}
    ]
    mode, focus_x, _ = classify_scene_mode(faces_corner, facecam, 1920, 1080)
    assert mode == LayoutMode.STACKED
    assert focus_x is None

    # 2. Rosto grande no centro (Just Chatting câmera cheia) -> SOLO focado no rosto
    faces_fullcam = [
        {"bbox": {"x": 760, "y": 220, "w": 380, "h": 420}, "center_x_ratio": 0.495, "area_ratio": 0.077}
    ]
    mode2, focus_x2, _ = classify_scene_mode(faces_fullcam, facecam, 1920, 1080)
    assert mode2 == LayoutMode.SOLO
    assert focus_x2 == pytest.approx(0.495, abs=1e-4)

    # 3. Sem rosto detectado -> mantém STACKED
    mode3, _, _ = classify_scene_mode([], facecam, 1920, 1080)
    assert mode3 == LayoutMode.STACKED


def test_plan_dynamic_layout_segments_funde_iguais_e_preserva_trocas(monkeypatch):
    detector = SceneDetector()
    facecam = Rectangle(40, 40, 320, 240)

    # Simula 3 cortes em 2.0s, 2.2s (micro-corte ignorado) e 5.0s em um clipe [10.0s .. 18.0s]
    monkeypatch.setattr(
        detector,
        "detect_cuts",
        lambda *a, **kw: [
            SceneCut(timestamp_s=12.0, score=0.5),
            SceneCut(timestamp_s=12.2, score=0.5),  # muito próximo de 12.0s
            SceneCut(timestamp_s=15.0, score=0.6),
        ],
    )

    def _fake_classifier(abs_t: float):
        if 12.0 <= abs_t < 15.0:
            return LayoutMode.SOLO, 0.52, "just chatting"
        return LayoutMode.STACKED, None, "gameplay"

    segs = detector.plan_dynamic_layout_segments(
        video_path="dummy.mp4",
        start_s=10.0,
        duration_s=8.0,
        facecam_rect=facecam,
        source_w=1920,
        source_h=1080,
        frame_classifier=_fake_classifier,
    )
    assert len(segs) == 3
    assert [s.mode for s in segs] == [LayoutMode.STACKED, LayoutMode.SOLO, LayoutMode.STACKED]
    assert segs[0].start_s == 0.0 and segs[0].end_s == 2.0
    assert segs[1].start_s == 2.0 and segs[1].end_s == 5.0
    assert segs[1].focus_center_x_ratio == pytest.approx(0.52, abs=1e-4)
    assert segs[2].start_s == 5.0 and segs[2].end_s == 8.0

    # Quando todas as cenas classificam como STACKED, funde em 1 único segmento
    segs_same = detector.plan_dynamic_layout_segments(
        video_path="dummy.mp4",
        start_s=10.0,
        duration_s=8.0,
        facecam_rect=facecam,
        source_w=1920,
        source_h=1080,
        frame_classifier=lambda _t: (LayoutMode.STACKED, None, "gameplay"),
    )
    assert len(segs_same) == 1
    assert segs_same[0].start_s == 0.0 and segs_same[0].end_s == 8.0


def test_build_segmented_filter_graph_e_render_ffmpeg_real(tmp_path: Path):
    if not SYNTHETIC.is_file():
        pytest.skip("Mídia sintética não disponível.")

    cfg = ChannelLayoutConfig(
        channel_id="teste_dinamico",
        mode=LayoutMode.STACKED,
        facecam_rect=Rectangle(40, 40, 320, 240),
        stacked_facecam_height=720,
    )
    segments = [
        SceneLayoutSegment(start_s=0.0, end_s=2.0, mode=LayoutMode.STACKED, reason="gameplay"),
        SceneLayoutSegment(start_s=2.0, end_s=4.0, mode=LayoutMode.SOLO, focus_center_x_ratio=0.5, reason="just chatting"),
    ]

    engine = LayoutEngine()
    fg = engine.build_segmented_filter_graph(cfg, 1280, 720, segments)
    assert "split=2[in0][in1]" in fg
    assert "vstack=inputs=2,setsar=1[seg0]" in fg
    assert "[seg0][seg1]concat=n=2:v=1:a=0[outv]" in fg

    out_mp4 = tmp_path / "dinamico_9x16.mp4"
    errors = []
    ok = render_vertical_ffmpeg(
        output_path=out_mp4,
        start_s=0.0,
        duration_s=4.0,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        encoder_manager=HardwareEncoderManager(),
        source_path=SYNTHETIC,
        layout_config=cfg,
        layout_segments=segments,
        error_out=errors,
    )
    assert ok, f"Render dinâmico falhou: {errors}"
    assert out_mp4.is_file() and out_mp4.stat().st_size > 1000

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,width,height:format=duration",
            "-of",
            "json",
            str(out_mp4),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(probe.stdout)
    v_stream = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v_stream["width"] == 1080
    assert v_stream["height"] == 1920
    assert 3.5 <= float(info["format"]["duration"]) <= 4.5


def test_endpoint_analyze_scenes():
    if not SYNTHETIC.is_file():
        pytest.skip("Mídia sintética não disponível.")

    tc = TestClient(app)
    resp = tc.post(
        "/api/v1/studio/layouts/analyze-scenes",
        json={
            "video_path": str(SYNTHETIC),
            "inicio_s": 0.0,
            "fim_s": 4.0,
            "facecam_rect": {"x": 40, "y": 40, "w": 320, "h": 240},
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "segments" in body and len(body["segments"]) >= 1
    assert "has_switch" in body
    assert body["source_width"] > 0 and body["source_height"] > 0
