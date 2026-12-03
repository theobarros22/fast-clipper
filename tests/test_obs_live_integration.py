"""
Testes do seam único `resolve_clip_layout_segments` integrando OBS WebSocket v5
(ObsSceneTimeline) + fallback visual (SceneDetector) no render_core e no LiveManager.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from fastclipper.ingest.obs_websocket import ObsSceneTimeline
from fastclipper.layouts.config import ChannelLayoutConfig, LayoutMode, Rectangle
from fastclipper.layouts.scene_detector import (
    SceneDetector,
    SceneLayoutSegment,
    resolve_clip_layout_segments,
)
from fastclipper.rendering.encoder import HardwareEncoderManager
from fastclipper.rendering.render_core import render_vertical_ffmpeg

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC = ROOT / "tests" / "fixtures" / "synthetic" / "sintetico_gameplay_facecam.mp4"


def test_resolve_prioriza_obs_timeline_sem_chamar_scene_detector(monkeypatch):
    # Se o SceneDetector fosse chamado, falharia o teste
    def _boom(*args, **kwargs):
        raise AssertionError("SceneDetector não deve ser chamado quando ObsSceneTimeline já tem eventos.")

    monkeypatch.setattr(SceneDetector, "plan_dynamic_layout_segments", _boom)

    tl = ObsSceneTimeline(scene_layout_map={"GTA Gameplay": "stacked", "Just Chatting": "solo"})
    tl.record_scene("GTA Gameplay", timestamp_s=1000.0)
    tl.record_scene("Just Chatting", timestamp_s=1002.0)

    segs = resolve_clip_layout_segments(
        video_path="dummy.mp4",
        start_s=0.0,
        duration_s=4.0,
        facecam_rect=Rectangle(40, 40, 320, 240),
        source_w=1280,
        source_h=720,
        dynamic_scene_switch=True,
        obs_timeline=tl,
        obs_clip_start_epoch_s=1000.0,
        obs_clip_end_epoch_s=1004.0,
    )
    assert [s.mode for s in segs] == [LayoutMode.STACKED, LayoutMode.SOLO]
    assert segs[0].start_s == 0.0 and segs[0].end_s == 2.0
    assert segs[1].start_s == 2.0 and segs[1].end_s == 4.0


def test_resolve_cai_para_scene_detector_quando_obs_vazio(monkeypatch):
    called = {"count": 0}

    def _fake_plan(self, **kwargs):
        called["count"] += 1
        return [SceneLayoutSegment(start_s=0.0, end_s=4.0, mode=LayoutMode.STACKED, reason="visual")]

    monkeypatch.setattr(SceneDetector, "plan_dynamic_layout_segments", _fake_plan)

    tl_vazia = ObsSceneTimeline()
    segs = resolve_clip_layout_segments(
        video_path="dummy.mp4",
        start_s=0.0,
        duration_s=4.0,
        facecam_rect=Rectangle(40, 40, 320, 240),
        source_w=1280,
        source_h=720,
        dynamic_scene_switch=True,
        obs_timeline=tl_vazia,
        obs_clip_start_epoch_s=1000.0,
        obs_clip_end_epoch_s=1004.0,
    )
    assert called["count"] == 1
    assert len(segs) == 1 and segs[0].reason == "visual"


def test_render_vertical_usa_obs_timeline_em_ffmpeg_real(tmp_path: Path):
    if not SYNTHETIC.is_file():
        pytest.skip("Mídia sintética não disponível.")

    tl = ObsSceneTimeline(scene_layout_map={"Gameplay": "stacked", "Just Chatting": "solo"})
    tl.record_scene("Gameplay", timestamp_s=2000.0)
    tl.record_scene("Just Chatting", timestamp_s=2002.0)

    cfg = ChannelLayoutConfig(
        channel_id="live_obs_test",
        mode=LayoutMode.STACKED,
        facecam_rect=Rectangle(40, 40, 320, 240),
        stacked_facecam_height=720,
    )
    out_mp4 = tmp_path / "live_obs_switch.mp4"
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
        obs_timeline=tl,
        obs_clip_start_epoch_s=2000.0,
        obs_clip_end_epoch_s=2004.0,
        error_out=errors,
    )
    assert ok, f"Render via OBS timeline falhou: {errors}"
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
    v = next(s for s in info["streams"] if s["codec_type"] == "video")
    assert v["width"] == 1080 and v["height"] == 1920
    assert 3.5 <= float(info["format"]["duration"]) <= 4.5
