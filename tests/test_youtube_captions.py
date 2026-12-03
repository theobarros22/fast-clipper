import importlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fastclipper.transcribe import youtube_captions as yc

app_module = importlib.import_module("fastclipper.api.app")

FIXTURE_JSON3 = Path(__file__).resolve().parent / "fixtures" / "youtube_json3_amostra.json"
FIXTURE_VIDEO = Path("tests/fixtures/synthetic/sintetico_gameplay_facecam.mp4")


def _track(url: str, ext: str = "json3"):
    return [{"url": url, "ext": ext}]


def test_select_caption_track_priority_and_fallbacks():
    # 1. "<idioma>-orig" tem prioridade máxima
    info1 = {
        "automatic_captions": {
            "pt-orig": _track("https://yt.example/pt-orig"),
            "pt": _track("https://yt.example/pt"),
            "en-orig": _track("https://yt.example/en-orig"),
        }
    }
    t1 = yc.select_caption_track(info1, "pt")
    assert t1 is not None and t1["url"] == "https://yt.example/pt-orig"

    # 2. "<idioma>" quando não há "<idioma>-orig"
    info2 = {
        "automatic_captions": {
            "es": _track("https://yt.example/es"),
            "en-orig": _track("https://yt.example/en-orig"),
        }
    }
    t2 = yc.select_caption_track(info2, "es")
    assert t2 is not None and t2["url"] == "https://yt.example/es"

    # 3. Única chave terminada em "-orig"
    info3 = {
        "automatic_captions": {
            "fr-orig": _track("https://yt.example/fr-orig"),
            "de": _track("https://yt.example/de"),
        }
    }
    t3 = yc.select_caption_track(info3, "es")
    assert t3 is not None and t3["url"] == "https://yt.example/fr-orig"

    # 4. "pt-orig" quando há múltiplas "-orig" e nenhuma casa o idioma pedido
    info4 = {
        "automatic_captions": {
            "pt-orig": _track("https://yt.example/pt-orig"),
            "en-orig": _track("https://yt.example/en-orig"),
        }
    }
    t4 = yc.select_caption_track(info4, "es")
    assert t4 is not None and t4["url"] == "https://yt.example/pt-orig"

    # 5. "en-orig" quando não há "pt-orig"
    info5 = {
        "automatic_captions": {
            "de-orig": _track("https://yt.example/de-orig"),
            "en-orig": _track("https://yt.example/en-orig"),
        }
    }
    t5 = yc.select_caption_track(info5, "es")
    assert t5 is not None and t5["url"] == "https://yt.example/en-orig"

    # 6. Fallback para legenda manual em subtitles no idioma do vídeo (só json3)
    info6 = {
        "language": "pt",
        "automatic_captions": {"pt-orig": _track("https://yt.example/vtt", ext="vtt")},
        "subtitles": {
            "pt-BR": [
                {"url": "https://yt.example/sub.vtt", "ext": "vtt"},
                {"url": "https://yt.example/sub.json3", "ext": "json3"},
            ]
        },
    }
    t6 = yc.select_caption_track(info6, "pt")
    assert t6 is not None and t6["url"] == "https://yt.example/sub.json3"
    assert t6["source"] == "subtitles"

    # 7. Sem faixa json3 disponível
    info7 = {
        "automatic_captions": {"pt-orig": _track("https://yt.example/only-vtt", ext="vtt")},
        "subtitles": {},
    }
    assert yc.select_caption_track(info7, "pt") is None


def test_parse_json3_words_timing_and_cleaning():
    data = json.loads(FIXTURE_JSON3.read_text(encoding="utf-8"))
    words = yc.parse_json3(data)
    assert len(words) == 9
    textos = [w.word for w in words]
    assert textos == ["Olha", "essa", "jogada", "insana", "Meu", "Deus", "corre!", "clipa", "agora"]
    assert all("[" not in w.word for w in words)

    for idx, w in enumerate(words):
        assert w.end_s >= w.start_s
        if idx > 0:
            assert w.start_s >= words[idx - 1].start_s

    # Primeiro evento: 1000ms -> 1400ms (próxima palavra)
    assert words[0].start_s == 1.0
    assert words[0].end_s == 1.4
    # Última palavra do primeiro evento: 1000+1500=2500ms -> 1000+2400=3400ms
    assert words[3].start_s == 2.5
    assert words[3].end_s == 3.4


def test_parse_json3_with_offset():
    data = json.loads(FIXTURE_JSON3.read_text(encoding="utf-8"))
    words = yc.parse_json3(data, offset_s=3.5)
    # Palavras antes de 3.5s saem; "Meu" (4.0s) vira 0.5s
    assert [w.word for w in words] == ["Meu", "Deus", "corre!", "clipa", "agora"]
    assert words[0].start_s == 0.5
    assert all(w.start_s >= 0.0 for w in words)


def test_transcribe_endpoint_auto_youtube_skips_whisper(monkeypatch, tmp_path):
    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    data = json.loads(FIXTURE_JSON3.read_text(encoding="utf-8"))
    parsed_words = yc.parse_json3(data)

    # Cria sidecar de legenda para o vídeo de teste (removido no finally)
    meta_file = yc.save_caption_meta(
        FIXTURE_VIDEO.resolve(),
        origin_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        caption_url="https://yt.example/track.json3",
        caption_lang="pt-orig",
        caption_source="automatic_captions",
    )

    def _fail_whisper(*args, **kwargs):
        raise AssertionError("Whisper não deveria ser chamado quando há faixa do YouTube válida!")

    monkeypatch.setattr(app_module.whisper_service, "transcribe", _fail_whisper)
    monkeypatch.setattr(yc, "fetch_youtube_words", lambda url, **kw: parsed_words)

    client = TestClient(app_module.app)
    try:
        res = client.post(
            "/api/v1/studio/transcribe",
            json={"video_path": str(FIXTURE_VIDEO), "language": "pt", "engine": "auto"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["engine"] == "youtube"
        assert len(body["words"]) == 9
        assert "jogada" in body["full_text"]
        # Mesmas chaves da resposta do Whisper + engine
        expected_keys = {
            "file_sha256",
            "language",
            "model_name",
            "duration_s",
            "words",
            "full_text",
            "from_cache",
            "device",
            "engine",
        }
        assert set(body.keys()) == expected_keys
    finally:
        meta_file.unlink(missing_ok=True)


def test_transcribe_endpoint_local_and_fallback_and_422(monkeypatch):
    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    called = {"count": 0}

    def _fake_whisper(*args, **kwargs):
        called["count"] += 1
        return {
            "file_sha256": "abc123",
            "language": "pt",
            "model_name": "small",
            "duration_s": 5.0,
            "words": [{"word": "teste", "start_s": 0.0, "end_s": 0.5}],
            "full_text": "teste",
            "from_cache": False,
            "device": "cpu",
        }

    monkeypatch.setattr(app_module.whisper_service, "transcribe", _fake_whisper)
    client = TestClient(app_module.app)

    # 1. Arquivo local sem sidecar no modo auto -> chama Whisper
    meta_path = yc.caption_meta_path(FIXTURE_VIDEO.resolve())
    meta_path.unlink(missing_ok=True)
    res_local = client.post(
        "/api/v1/studio/transcribe",
        json={"video_path": str(FIXTURE_VIDEO), "language": "pt", "engine": "auto"},
    )
    assert res_local.status_code == 200
    body_local = res_local.json()
    assert body_local["engine"] == "whisper"
    assert called["count"] == 1

    # 2. Modo youtube sem faixa -> HTTP 422 em português
    res_422 = client.post(
        "/api/v1/studio/transcribe",
        json={"video_path": str(FIXTURE_VIDEO), "language": "pt", "engine": "youtube"},
    )
    assert res_422.status_code == 422
    assert "YouTube" in res_422.json()["detail"]

    # 3. Falha ao baixar a faixa no modo auto -> recua para o Whisper
    meta_file = yc.save_caption_meta(
        FIXTURE_VIDEO.resolve(),
        origin_url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        caption_url="https://yt.example/broken.json3",
        caption_lang="pt-orig",
    )
    monkeypatch.setattr(yc, "fetch_youtube_words", lambda url, **kw: None)
    try:
        res_fb = client.post(
            "/api/v1/studio/transcribe",
            json={"video_path": str(FIXTURE_VIDEO), "language": "pt", "engine": "auto"},
        )
        assert res_fb.status_code == 200
        assert res_fb.json()["engine"] == "whisper"
        assert called["count"] == 2
        assert set(res_fb.json().keys()) == set(body_local.keys())
    finally:
        meta_file.unlink(missing_ok=True)
