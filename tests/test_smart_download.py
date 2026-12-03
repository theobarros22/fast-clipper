"""
Testes do download inteligente em 2 etapas (somente áudio + download_ranges via yt-dlp).
"""

from __future__ import annotations

import importlib
import shutil
import sys
import types
from pathlib import Path
from typing import Any, Dict, List

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app
from fastclipper.ingest.vod_ingest import VodIngestor
from fastclipper.live.youtube_live import SecuritySSRFError
from fastclipper.storage.sqlite_store import SQLiteStore

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC = ROOT / "tests" / "fixtures" / "synthetic" / "sintetico_gameplay_facecam.mp4"


def _install_fake_yt_dlp(monkeypatch, captured_opts: List[Dict[str, Any]], media_src: Path):
    fake_mod = types.ModuleType("yt_dlp")
    fake_utils = types.ModuleType("yt_dlp.utils")

    def _download_range_func(chapters, ranges):
        return {"chapters": chapters, "ranges": list(ranges)}

    fake_utils.download_range_func = _download_range_func  # type: ignore[attr-defined]

    class _FakeYDL:
        def __init__(self, opts):
            self.opts = dict(opts)
            captured_opts.append(self.opts)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download=True):
            info = {
                "id": "vid123",
                "ext": "m4a" if "bestaudio" in str(self.opts.get("format", "")) and "bestvideo" not in str(self.opts.get("format", "")) else "mp4",
                "title": "Live GTA VI Teste",
                "duration": 3600.0,
                "language": "pt",
                "subtitles": {},
                "automatic_captions": {},
            }
            if download:
                out_path = Path(self.prepare_filename(info))
                out_path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(media_src, out_path)
            return info

        def prepare_filename(self, info):
            tmpl = str(self.opts["outtmpl"])
            return tmpl.replace("%(id)s", info["id"]).replace("%(ext)s", info["ext"])

    fake_mod.YoutubeDL = _FakeYDL  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "yt_dlp", fake_mod)
    monkeypatch.setitem(sys.modules, "yt_dlp.utils", fake_utils)


def test_download_audio_only_baixa_so_audio_e_registra(tmp_path: Path, monkeypatch):
    if not SYNTHETIC.is_file():
        pytest.skip("Mídia sintética não disponível.")

    captured: List[Dict[str, Any]] = []
    _install_fake_yt_dlp(monkeypatch, captured, SYNTHETIC)

    store = SQLiteStore(tmp_path / "studio.db")
    ing = VodIngestor(store=store, projects_root=tmp_path / "projects")

    saved = ing.download_audio_only(
        url="https://www.youtube.com/watch?v=vid123",
        authorization_ref="autorizado_teste",
    )
    assert saved["origin_type"] == "yt_dlp_audio"
    assert saved["audio_only"] is True
    assert saved["width"] == 0 and saved["height"] == 0
    assert Path(saved["file_path"]).is_file()
    assert len(captured) == 1
    assert "bestaudio" in captured[0]["format"]
    assert "bestvideo" not in captured[0]["format"]


def test_download_audio_only_bloqueia_ssrf_e_sem_autorizacao(tmp_path: Path):
    store = SQLiteStore(tmp_path / "studio.db")
    ing = VodIngestor(store=store, projects_root=tmp_path / "projects")

    with pytest.raises(ValueError, match="authorization_ref"):
        ing.download_audio_only("https://www.youtube.com/watch?v=abc", authorization_ref="")

    with pytest.raises(SecuritySSRFError):
        ing.download_audio_only("http://127.0.0.1:8000/interno.mp4", authorization_ref="ok")


def test_download_ranges_aplica_padding_e_registra_trechos(tmp_path: Path, monkeypatch):
    if not SYNTHETIC.is_file():
        pytest.skip("Mídia sintética não disponível.")

    captured: List[Dict[str, Any]] = []
    _install_fake_yt_dlp(monkeypatch, captured, SYNTHETIC)

    store = SQLiteStore(tmp_path / "studio.db")
    ing = VodIngestor(store=store, projects_root=tmp_path / "projects")

    clips = ing.download_ranges(
        url="https://www.youtube.com/watch?v=vid123",
        ranges=[(120.0, 145.0), (3600.0, 3625.0)],
        authorization_ref="autorizado_teste",
        padding_s=1.5,
    )
    assert len(clips) == 2
    assert len(captured) == 2
    assert captured[0]["download_ranges"]["ranges"] == [(118.5, 146.5)]
    assert captured[1]["download_ranges"]["ranges"] == [(3598.5, 3626.5)]
    assert clips[0]["origin_type"] == "yt_dlp_range"
    assert clips[0]["requested_start_s"] == 120.0
    assert clips[0]["downloaded_start_s"] == 118.5
    assert Path(clips[0]["file_path"]).is_file()

    # Intervalo inválido levanta ValueError
    with pytest.raises(ValueError):
        ing.download_ranges(
            url="https://www.youtube.com/watch?v=vid123",
            ranges=[(50.0, 40.0)],
            authorization_ref="autorizado_teste",
        )


def test_endpoints_download_inteligente(tmp_path: Path, monkeypatch):
    app_mod = importlib.import_module("fastclipper.api.app")
    tc = TestClient(app)

    monkeypatch.setattr(
        app_mod.vod_ingestor,
        "download_audio_only",
        lambda **kw: {"source_id": "src_aud", "origin_type": "yt_dlp_audio", "audio_only": True, "file_path": "a.m4a"},
    )
    monkeypatch.setattr(
        app_mod.vod_ingestor,
        "download_ranges",
        lambda **kw: [{"source_id": "src_r1", "origin_type": "yt_dlp_range", "requested_start_s": 10.0, "requested_end_s": 30.0}],
    )

    r1 = tc.post(
        "/api/v1/studio/sources/download-audio",
        json={"url": "https://www.youtube.com/watch?v=vid123", "authorization_ref": "ok"},
    )
    assert r1.status_code == 200, r1.text
    assert r1.json()["audio_only"] is True

    r2 = tc.post(
        "/api/v1/studio/sources/download-ranges",
        json={
            "url": "https://www.youtube.com/watch?v=vid123",
            "ranges": [{"inicio_s": 10.0, "fim_s": 30.0}],
            "authorization_ref": "ok",
            "padding_s": 1.0,
        },
    )
    assert r2.status_code == 200, r2.text
    assert r2.json()["count"] == 1

    # Validação Pydantic rejeita fim_s <= inicio_s
    r_bad = tc.post(
        "/api/v1/studio/sources/download-ranges",
        json={
            "url": "https://www.youtube.com/watch?v=vid123",
            "ranges": [{"inicio_s": 30.0, "fim_s": 10.0}],
            "authorization_ref": "ok",
        },
    )
    assert r_bad.status_code == 422
