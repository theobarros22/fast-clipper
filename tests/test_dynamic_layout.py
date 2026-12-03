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


def test_corte_exato_no_frame_29_97fps_zero_flash(tmp_path: Path):
    """Prova frame a frame em 29.97 fps (30000/1001) que a troca STACKED -> SOLO cai no frame exato do corte (0 flash)."""
    cv2 = pytest.importorskip("cv2")

    # Gera vídeo sintético 29.97 fps:
    # - Cena 1 (2s): fundo AZUL (gameplay) + facecam VERMELHA em (40,40,320,240)
    # - Cena 2 (2s): fundo VERDE (Just Chatting câmera cheia) + marcador MAGENTA em (40,40,320,240)
    #   (o marcador magenta fora do crop central garante que até 1 frame atrasado em STACKED
    #   apareceria magenta no topo e falharia imediatamente!)
    src_mp4 = tmp_path / "corte_2997.mp4"
    cmd_gen = [
        "ffmpeg",
        "-loglevel",
        "error",
        "-y",
        "-f",
        "lavfi",
        "-i",
        "color=c=#0000CC:s=1280x720:r=30000/1001:d=2.002,drawbox=x=40:y=40:w=320:h=240:color=#FF0000:t=fill",
        "-f",
        "lavfi",
        "-i",
        "color=c=#00FF00:s=1280x720:r=30000/1001:d=2.002,drawbox=x=40:y=40:w=320:h=240:color=#FF00FF:t=fill",
        "-filter_complex",
        "[0:v][1:v]concat=n=2:v=1:a=0[v]",
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "30",
        str(src_mp4),
    ]
    subprocess.run(cmd_gen, check=True, capture_output=True, text=True, timeout=60)

    # Descobre o índice exato do frame de corte e o total de frames diretamente na fixture de origem
    src_cap = cv2.VideoCapture(str(src_mp4))
    source_cut_frame = None
    source_total_frames = 0
    try:
        while True:
            ret, sframe = src_cap.read()
            if not ret or sframe is None:
                break
            sb, sg, sr = [int(x) for x in sframe[500, 900]]
            if source_cut_frame is None and sg > 150 and sb < 80:
                source_cut_frame = source_total_frames
            source_total_frames += 1
    finally:
        src_cap.release()
    assert source_cut_frame is not None and source_cut_frame > 0

    facecam = Rectangle(40, 40, 320, 240)
    cfg = ChannelLayoutConfig(
        channel_id="frame_exact",
        mode=LayoutMode.STACKED,
        facecam_rect=facecam,
        stacked_facecam_height=720,
    )

    detector = SceneDetector()
    # Classifica cada segmento pela cor dominante do frame: azul+vermelho -> STACKED, verde -> SOLO
    def _color_classifier(abs_t: float):
        cap = cv2.VideoCapture(str(src_mp4))
        try:
            cap.set(cv2.CAP_PROP_POS_MSEC, abs_t * 1000.0)
            ok, frame = cap.read()
            assert ok and frame is not None
            b, g, r = frame[500, 900]
            if int(g) > 150 and int(b) < 80:
                return LayoutMode.SOLO, 0.5, "just chatting"
            return LayoutMode.STACKED, None, "gameplay"
        finally:
            cap.release()

    segments = detector.plan_dynamic_layout_segments(
        video_path=src_mp4,
        start_s=0.0,
        duration_s=4.004,
        facecam_rect=facecam,
        source_w=1280,
        source_h=720,
        frame_classifier=_color_classifier,
    )
    assert [s.mode for s in segments] == [LayoutMode.STACKED, LayoutMode.SOLO]

    out_mp4 = tmp_path / "saida_exata.mp4"
    errors = []
    ok = render_vertical_ffmpeg(
        output_path=out_mp4,
        start_s=0.0,
        duration_s=4.004,
        ffmpeg_bin="ffmpeg",
        ffprobe_bin="ffprobe",
        encoder_manager=HardwareEncoderManager(),
        source_path=src_mp4,
        layout_config=cfg,
        layout_segments=segments,
        error_out=errors,
    )
    assert ok, f"Render falhou: {errors}"

    # Verifica CADA frame do vídeo final 1080x1920:
    # - Cena 1 (STACKED): topo (y=360) VERMELHO e base (y=1320) AZUL
    # - Cena 2 (SOLO): topo (y=360) VERDE e base (y=1320) VERDE
    # - ZERO frames com mistura ou layout errado (0 flash)!
    cap = cv2.VideoCapture(str(out_mp4))
    states = []
    try:
        while True:
            ret, frame = cap.read()
            if not ret or frame is None:
                break
            tb, tg, tr = [int(x) for x in frame[360, 540]]
            bb, bg, br = [int(x) for x in frame[1320, 540]]
            is_stacked = (tr > 150 and tb < 80) and (bb > 150 and br < 80)
            is_solo_green = (tg > 150 and tr < 80) and (bg > 150 and br < 80)
            assert is_stacked or is_solo_green, (
                f"Frame {len(states)} com flash/layout incorreto: topo BGR=({tb},{tg},{tr}), base BGR=({bb},{bg},{br})"
            )
            states.append("stacked" if is_stacked else "solo")
    finally:
        cap.release()

    assert len(states) == source_total_frames, (
        f"Contagem de frames divergiu: saída={len(states)} vs origem={source_total_frames}"
    )
    first_solo = states.index("solo")
    assert first_solo == source_cut_frame, (
        f"Troca de layout deslocada: first_solo={first_solo}, source_cut_frame={source_cut_frame}"
    )
    assert all(s == "stacked" for s in states[:first_solo]), "Layout alternou antes da hora"
    assert all(s == "solo" for s in states[first_solo:]), "Flash de layout empilhado após o corte"


def test_presets_api_persiste_hud_protected_zones_e_migra_sqlite_legado(tmp_path: Path):
    import sqlite3
    from fastclipper.storage.sqlite_store import SQLiteStore

    # 1. Banco legado sem coluna hud_protected_zones_json migra sem perder linhas
    legacy_db = tmp_path / "legado.db"
    with sqlite3.connect(str(legacy_db)) as conn:
        conn.executescript(
            """
            CREATE TABLE channel_presets (
                channel_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                layout_mode TEXT NOT NULL,
                facecam_rect_json TEXT,
                gameplay_rect_json TEXT,
                stacked_facecam_height INTEGER NOT NULL DEFAULT 720,
                updated_at REAL NOT NULL
            );
            INSERT INTO channel_presets VALUES ('ch_old', 'Canal Antigo', 'stacked', '{"x":10,"y":10,"w":200,"h":150}', NULL, 720, 100.0);
            """
        )

    st = SQLiteStore(legacy_db)
    old = st.get_channel_preset("ch_old")
    assert old is not None and old["hud_protected_zones"] == []

    # 2. Endpoint Studio salva, lê e remove preset com hud_protected_zones
    tc = TestClient(app)
    r_save = tc.post(
        "/api/v1/studio/presets",
        json={
            "channel_id": "ch_gta_hud",
            "name": "GTA HUD Safe",
            "layout_mode": "stacked",
            "facecam_rect": {"x": 190, "y": 155, "w": 270, "h": 276},
            "hud_protected_zones": [{"x": 20, "y": 820, "w": 300, "h": 220}],
            "stacked_facecam_height": 720,
        },
    )
    assert r_save.status_code == 200, r_save.text
    assert r_save.json()["hud_protected_zones"] == [{"x": 20, "y": 820, "w": 300, "h": 220}]

    r_get = tc.get("/api/v1/studio/presets/ch_gta_hud")
    assert r_get.status_code == 200
    assert r_get.json()["hud_protected_zones"] == [{"x": 20, "y": 820, "w": 300, "h": 220}]

    r_del = tc.delete("/api/v1/studio/presets/ch_gta_hud")
    assert r_del.status_code == 200 and r_del.json()["deleted"] is True
    assert tc.get("/api/v1/studio/presets/ch_gta_hud").status_code == 404


