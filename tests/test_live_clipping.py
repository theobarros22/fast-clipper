import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from fastclipper.api.app import app
from fastclipper.live.live_manager import LiveClipSession
from fastclipper.live.youtube_live import SecuritySSRFError, YouTubeLiveIngestor
from fastclipper.queue.durable_queue import DurableTaskQueue
from fastclipper.rendering.pipeline_runner import PipelineRunner

FIXTURE_VIDEO = Path("tests/fixtures/synthetic/sintetico_gameplay_facecam.mp4")


def test_live_ssrf_allows_youtube_and_x_blocks_private(tmp_path):
    yt = YouTubeLiveIngestor("https://www.youtube.com/watch?v=abc123", tmp_path / "yt")
    assert yt.detect_platform("https://www.youtube.com/watch?v=abc123") == "youtube"

    x_live = YouTubeLiveIngestor("https://x.com/usuario/status/123456789", tmp_path / "x")
    assert x_live.detect_platform("https://x.com/usuario/status/123456789") == "x"

    tw = YouTubeLiveIngestor("https://twitter.com/i/broadcasts/1OyKAV", tmp_path / "tw")
    assert tw.detect_platform("https://twitter.com/i/broadcasts/1OyKAV") == "x"

    twitch = YouTubeLiveIngestor("https://www.twitch.tv/streamer", tmp_path / "twitch")
    assert twitch.detect_platform("https://www.twitch.tv/streamer") == "twitch"

    kick = YouTubeLiveIngestor("https://kick.com/streamer", tmp_path / "kick")
    assert kick.detect_platform("https://kick.com/streamer") == "kick"

    for bad in ("http://127.0.0.1:8000/secret", "http://localhost/live", "https://evil.internal/stream.m3u8"):
        with pytest.raises(SecuritySSRFError):
            YouTubeLiveIngestor(bad, tmp_path / "bad")


def test_live_session_segments_and_instant_clip(tmp_path):
    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    queue = DurableTaskQueue()
    out_dir = tmp_path / "clips_out"
    runner = PipelineRunner(queue=queue, output_dir=out_dir)

    session = LiveClipSession(
        session_id="live_test_01",
        url="https://x.com/streamer/status/999",
        session_dir=tmp_path / "live_session",
        pipeline_runner=runner,
        segment_duration_s=2.0,
        stream_resolver=lambda _: str(FIXTURE_VIDEO.resolve()),
    )
    session.start()
    try:
        # Aguarda o FFmpeg produzir e registrar segmentos no buffer
        deadline = time.time() + 15.0
        while time.time() < deadline:
            session._scan_new_segments(include_last=not session.running)
            if len(session.buffer) >= 1 and (not session.running or len(session.buffer) >= 2):
                break
            time.sleep(0.3)

        assert len(session.buffer) >= 1
        res = session.mark_and_clip(pre_s=3.0, post_s=0.0, titulo="Teste Live X", background=False)
        assert res["status"] == "done", res
        assert res["filename"]
        clip_path = out_dir / res["filename"]
        assert clip_path.is_file()
        assert clip_path.stat().st_size > 1000
    finally:
        session.stop()


def test_live_session_auto_transcribe_subtitles(tmp_path):
    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    queue = DurableTaskQueue()
    out_dir = tmp_path / "clips_sub_out"
    runner = PipelineRunner(queue=queue, output_dir=out_dir)

    called = {"count": 0}

    def fake_transcribe(media_path, lang):
        called["count"] += 1
        assert media_path.is_file()
        assert lang == "pt"
        return {
            "full_text": "jogada insana ao vivo",
            "words": [
                {"word": "jogada", "start_s": 0.1, "end_s": 0.6},
                {"word": "insana", "start_s": 0.7, "end_s": 1.2},
                {"word": "ao", "start_s": 1.3, "end_s": 1.6},
                {"word": "vivo", "start_s": 1.7, "end_s": 2.2},
            ],
        }

    session = LiveClipSession(
        session_id="live_test_subs",
        url="https://www.youtube.com/watch?v=live123",
        session_dir=tmp_path / "live_subs",
        pipeline_runner=runner,
        segment_duration_s=2.0,
        default_render_opts={"burn_subtitles": True, "language": "pt", "layout": "solo"},
        stream_resolver=lambda _: str(FIXTURE_VIDEO.resolve()),
        transcribe_fn=fake_transcribe,
    )
    session.start()
    try:
        deadline = time.time() + 15.0
        while time.time() < deadline:
            session._scan_new_segments(include_last=not session.running)
            if len(session.buffer) >= 1 and (not session.running or len(session.buffer) >= 2):
                break
            time.sleep(0.3)

        res = session.mark_and_clip(pre_s=3.0, post_s=0.0, titulo="Live Legendada", background=False)
        assert res["status"] == "done", res
        assert called["count"] == 1
        assert res["transcript_text"] == "jogada insana ao vivo"
        assert (out_dir / res["filename"]).is_file()
    finally:
        session.stop()


def test_studio_live_api_endpoints():
    client = TestClient(app)

    st = client.get("/api/v1/studio/live/status")
    assert st.status_code == 200
    assert "active" in st.json()

    bad = client.post("/api/v1/studio/live/start", json={"url": "http://127.0.0.1:9000/internal"})
    assert bad.status_code == 400

    stop = client.post("/api/v1/studio/live/stop")
    assert stop.status_code == 200

    home = client.get("/")
    assert home.status_code == 200
    assert "btn-live-start" in home.text
    assert "live_keywords" in home.text
    assert "live_clip_duration" in home.text
    assert "live-monitor-player" in home.text
    assert "live_autoclip_mode" in home.text
    assert "btn-live-replay-buffer" in home.text
    assert "live-queue-wrap" in home.text
    assert "live-clips-feed-wrap" in home.text
    assert "btn-cleanup-live" in home.text
    assert "btn-copy-export-text" in home.text
    assert "innerHTML" not in home.text
    assert "alert(" not in home.text

    # Sem live ativa, stream de monitor retorna 404
    no_stream = client.get("/api/v1/studio/live/stream.mp4")
    assert no_stream.status_code == 404

    storage = client.get("/api/v1/studio/storage")
    assert storage.status_code == 200
    sjson = storage.json()
    assert "output_clips_mb" in sjson and "exports_mb" in sjson and "live_buffers_mb" in sjson

    cleanup = client.post("/api/v1/studio/live/cleanup")
    assert cleanup.status_code == 200
    assert "removed_sessions" in cleanup.json()


def test_live_auto_clip_keywords_trigger(tmp_path):
    runner = PipelineRunner(queue=DurableTaskQueue(), output_dir=tmp_path / "out")
    seg_file = tmp_path / "seg_00000.ts"
    seg_file.write_bytes(b"fake")

    session = LiveClipSession(
        session_id="live_kw_test",
        url="https://x.com/user/status/1",
        session_dir=tmp_path / "sess",
        pipeline_runner=runner,
        auto_clip=True,
        auto_clip_threshold_db=10.0,  # evita trigger por volume no teste unitário
        auto_clip_keywords=["Absurdo", "olha isso"],
        transcribe_fn=lambda _p, _l: {"full_text": "Cara, isso aqui foi ABSURDO demais!", "words": []},
    )
    triggered = session._evaluate_auto_clip_trigger(seg_file)
    assert triggered == "Auto Palavra: absurdo"
    assert "ABSURDO" in session.last_transcript_snippet


def test_live_control_flow_preview_suggestions_replay_and_discard(tmp_path):
    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    queue = DurableTaskQueue()
    out_dir = tmp_path / "clips_ctrl"
    runner = PipelineRunner(queue=queue, output_dir=out_dir)

    session = LiveClipSession(
        session_id="live_ctrl_01",
        url="https://www.twitch.tv/streamer",
        session_dir=tmp_path / "live_ctrl_sess",
        pipeline_runner=runner,
        segment_duration_s=2.0,
        auto_clip=True,
        auto_clip_mode="suggest_only",
        auto_clip_threshold_db=10.0,
        auto_clip_keywords=["urgente"],
        default_render_opts={"layout": "solo", "solo_align": "center"},
        stream_resolver=lambda _: str(FIXTURE_VIDEO.resolve()),
        transcribe_fn=lambda _p, _l: {"full_text": "Plantão urgente ao vivo", "words": []},
    )
    session.start()
    try:
        # 1. Monitor ao vivo em fMP4 produz cabeçalho MP4 válido (ftyp/moov)
        gen = session.iter_preview_fmp4(chunk_size=8192)
        first_chunk = next(gen)
        gen.close()
        assert len(first_chunk) > 0
        assert b"ftyp" in first_chunk or b"moov" in first_chunk

        # Aguarda segmentos no buffer
        deadline = time.time() + 15.0
        while time.time() < deadline:
            session._scan_new_segments(include_last=not session.running)
            if len(session.buffer) >= 1 and (not session.running or len(session.buffer) >= 2):
                break
            time.sleep(0.3)
        assert len(session.buffer) >= 1

        # 2. Marcação com post_window (+15s) pode ser visualizada e cancelada
        pending = session.mark_and_clip(pre_s=2.0, post_s=60.0, titulo="Aguardando Fim")
        assert pending["mode"] == "post_window"
        st1 = session.get_status()
        assert any(p["candidate_id"] == pending["candidate_id"] for p in st1["pending_items"])
        assert session.cancel_pending_mark(pending["candidate_id"]) is True
        st2 = session.get_status()
        assert not any(p["candidate_id"] == pending["candidate_id"] for p in st2["pending_items"])

        # 3. Modo suggest_only cria sugestões que podem ser ignoradas ou aprovadas
        seg0 = session.segments_dir / "seg_00000.ts"
        session._last_auto_clip_s = -999.0
        session._async_auto_clip_check(seg0, session.clock.current_time())
        st3 = session.get_status()
        assert len(st3["suggested_cuts"]) >= 1
        sug_id = st3["suggested_cuts"][0]["suggestion_id"]

        approved = session.approve_suggestion(sug_id, background=False)
        assert approved["status"] == "done"
        fname = approved["filename"]
        assert (out_dir / fname).is_file()

        # 4. Aprovar / manter clipe e remover do feed
        assert session.approve_clip(fname) is True
        assert session.get_status()["recent_clips"][-1]["approved"] is True

        # 5. Extrair replay bruto do buffer para corte fino no player principal
        replay = session.export_buffer_replay(dest_dir=tmp_path / "replays", duration_s=4.0)
        assert Path(replay["file_path"]).is_file()
        assert replay["duration_s"] >= 1.0

        # 6. Atualização dinâmica das regras em tempo real
        st4 = session.update_settings(auto_clip=False, auto_clip_mode="auto_render", auto_clip_keywords=["gol"])
        assert st4["auto_clip"] is False
        assert st4["auto_clip_mode"] == "auto_render"
        assert st4["auto_clip_keywords"] == ["gol"]

        assert session.remove_clip_entry(fname) is True
        assert len(session.get_status()["recent_clips"]) == 0
    finally:
        session.stop()


def test_suggestion_buffer_expiration_and_2s_rollback_warning(tmp_path):
    """Indica antes da exportação quando os fotogramas ou a margem de -2s já saíram do buffer."""
    import shutil
    from fastclipper.ingest.buffer import SegmentedBuffer

    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")
    src_video = FIXTURE_VIDEO
    seg_dir = tmp_path / "live_exp" / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    # Cria 3 segmentos sintéticos de 4s cada: [0..4], [4..8], [8..12]
    buf = SegmentedBuffer(buffer_dir=seg_dir, stream_id="exp_test", retention_seconds=60.0)
    for idx in range(3):
        seg_file = seg_dir / f"seg_{idx:05d}.ts"
        shutil.copyfile(src_video, seg_file)
        buf.add_segment(
            segment_id=idx,
            filename=seg_file.name,
            timestamp_inicio=idx * 4.0,
            timestamp_fim=(idx + 1) * 4.0,
        )

    session = LiveClipSession(
        session_id="exp_test",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        session_dir=tmp_path / "live_exp",
        pipeline_runner=None,
        segment_duration_s=4.0,
        retention_seconds=60.0,
        auto_clip=True,
        auto_clip_mode="suggest_only",
        stream_resolver=lambda u: str(src_video),
    )
    session.buffer = buf
    session.registered_indices = {0, 1, 2}
    session._next_t_start = 12.0
    session.clock._current_time = 12.0  # type: ignore[attr-defined]

    # Sugestão com entrada em 4.5s -> 9.5s (no início tudo está no buffer)
    session.suggested_cuts.append({
        "suggestion_id": "sug_exp01",
        "titulo": "Auto Pico",
        "inicio_s": 4.5,
        "fim_s": 9.5,
        "created_at": time.time(),
    })

    st_full = session.get_status()
    assert st_full["suggested_cuts"][0]["buffer_available"] is True
    assert st_full["suggested_cuts"][0]["can_rollback_2s"] is True
    assert st_full["suggested_cuts"][0]["availability_warning"] is None

    # Remove seg_00000.ts ([0..4s]) como se tivesse saído do buffer:
    # A entrada da sugestão (4.5s) ainda existe, mas recuar 2s (para 2.5s) não existe mais!
    (seg_dir / "seg_00000.ts").unlink()
    st_partial = session.get_status()
    sug_p = st_partial["suggested_cuts"][0]
    assert sug_p["buffer_available"] is True
    assert sug_p["can_rollback_2s"] is False
    assert sug_p["buffer_start_s"] == 4.0
    assert sug_p["availability_warning"] is not None

    replay = session.export_buffer_replay(
        dest_dir=tmp_path / "replays",
        inicio_s=0.0,
        fim_s=11.0,
        required_start_s=4.5,
    )
    assert replay["rollback_2s_available"] is False
    assert replay["truncated_start_s"] >= 3.5
    assert replay["warning"] is not None

    # Remove seg_00001.ts ([4..8s]): agora a entrada da sugestão (4.5s) saiu do buffer!
    (seg_dir / "seg_00001.ts").unlink()
    st_expired = session.get_status()
    sug_e = st_expired["suggested_cuts"][0]
    assert sug_e["buffer_available"] is False
    assert sug_e["can_rollback_2s"] is False
    assert "saíram do buffer" in (sug_e["availability_warning"] or "")

    # Aprovar ou reabrir deve falhar explicitamente ANTES de exportar, preservando a sugestão visível
    with pytest.raises(RuntimeError, match="saíram do buffer"):
        session.approve_suggestion("sug_exp01", background=False)
    assert len(session.suggested_cuts) == 1

    with pytest.raises(RuntimeError, match="saíram do buffer"):
        session.export_buffer_replay(
            dest_dir=tmp_path / "replays",
            inicio_s=0.0,
            fim_s=11.0,
            required_start_s=4.5,
        )


def test_approved_suggestion_holds_segments_while_render_slots_busy(tmp_path):
    """Garante que uma sugestão aprovada trava os segmentos enquanto aguarda vaga no semáforo."""
    import shutil
    import threading
    from types import SimpleNamespace
    from fastclipper.ingest.buffer import SegmentedBuffer

    if not FIXTURE_VIDEO.exists():
        pytest.skip("Fixture sintética não gerada.")

    seg_dir = tmp_path / "live_busy" / "segments"
    seg_dir.mkdir(parents=True, exist_ok=True)
    # Retenção curta (10s) para que segmentos sem lock expirem quando now_t = 30s
    buf = SegmentedBuffer(buffer_dir=seg_dir, stream_id="busy_test", retention_seconds=10.0)
    for idx in range(3):
        seg_file = seg_dir / f"seg_{idx:05d}.ts"
        shutil.copyfile(FIXTURE_VIDEO, seg_file)
        buf.add_segment(
            segment_id=idx,
            filename=seg_file.name,
            timestamp_inicio=idx * 4.0,
            timestamp_fim=(idx + 1) * 4.0,
        )

    out_clip = tmp_path / "out_busy.mp4"
    out_clip.write_bytes(b"ok")
    fake_runner = SimpleNamespace(
        render_clip=lambda params: SimpleNamespace(success=True, output_video_path=str(out_clip), error=None, metadata={})
    )

    session = LiveClipSession(
        session_id="busy_test",
        url="https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        session_dir=tmp_path / "live_busy",
        pipeline_runner=fake_runner,
        segment_duration_s=4.0,
        retention_seconds=10.0,
        auto_clip=True,
        auto_clip_mode="suggest_only",
        stream_resolver=lambda u: str(FIXTURE_VIDEO),
    )
    session.buffer = buf
    session.registered_indices = {0, 1, 2}
    session._next_t_start = 12.0
    session.clock._current_time = 12.0  # type: ignore[attr-defined]

    session.suggested_cuts.append({
        "suggestion_id": "sug_busy01",
        "titulo": "Auto Fila Cheia",
        "inicio_s": 0.5,
        "fim_s": 5.5,
        "created_at": time.time(),
    })

    # Ocupa as 2 vagas do semáforo antes de aprovar
    assert session._render_semaphore.acquire(blocking=False) is True
    assert session._render_semaphore.acquire(blocking=False) is True

    try:
        res = session.approve_suggestion("sug_busy01", background=True)
        assert res["status"] == "rendering"

        # Aguarda o worker entrar em "aguardando_fila"
        deadline = time.time() + 5.0
        while time.time() < deadline:
            st = session.get_status()
            if any(c["stage"] == "aguardando_fila" for c in st["active_cuts"]):
                break
            time.sleep(0.05)

        # Mesmo expirando por tempo (current_time=30s > 10s de retenção), os segmentos [0..4] e [4..8]
        # estão travados pelo job na fila e NÃO podem ser apagados pelo prune_expired;
        # apenas o segmento [8..12] (fora do intervalo 0.5..5.5) expira.
        removed = buf.prune_expired(30.0)
        removed_ids = {s.segment_id for s in removed}
        assert 0 not in removed_ids
        assert 1 not in removed_ids
        assert 2 in removed_ids
        assert (seg_dir / "seg_00000.ts").exists()
        assert (seg_dir / "seg_00001.ts").exists()
    finally:
        # Libera as 2 vagas ocupadas e espera o worker concluir e destravar os segmentos
        session._render_semaphore.release()
        session._render_semaphore.release()

    deadline = time.time() + 20.0
    while time.time() < deadline:
        st = session.get_status()
        if not st["active_cuts"] and st["clips_generated"] >= 1:
            break
        time.sleep(0.1)

    st_done = session.get_status()
    assert st_done["clips_generated"] == 1
    assert st_done["last_error"] is None
    # Após o término do render, o lock é liberado e os segmentos agora podem expirar normalmente
    removed_after = buf.prune_expired(30.0)
    assert {s.segment_id for s in removed_after} == {0, 1}
