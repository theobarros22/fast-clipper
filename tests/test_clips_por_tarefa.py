"""Cada corte pertence à tarefa que o criou: tarefas novas nunca herdam cortes (isolamento por instância)."""
import sys

from fastapi.testclient import TestClient

import fastclipper.api.app  # noqa: F401  (garante o carregamento do módulo)

app_mod = sys.modules["fastclipper.api.app"]
client = TestClient(app_mod.app)


def _clips():
    return [c["filename"] for c in client.get("/api/v1/studio/clips").json()]


def test_nova_tarefa_nao_herda_cortes_da_anterior():
    atual = client.get("/api/v1/studio/tasks/current").json()
    pasta_a = app_mod.pipeline_runner.output_dir
    assert pasta_a.name == atual["task_id"]
    (pasta_a / "clip_da_tarefa_a.mp4").write_bytes(b"\x00" * 16)
    assert "clip_da_tarefa_a.mp4" in _clips()

    nova = client.post("/api/v1/studio/tasks/new").json()
    assert nova["task_id"] != atual["task_id"]
    assert app_mod.pipeline_runner.output_dir.name == nova["task_id"]
    assert _clips() == []
    # o corte da tarefa anterior não pode ser servido nem apagado a partir da nova
    assert client.get("/api/v1/studio/video/clip_da_tarefa_a.mp4").status_code == 404
    assert client.delete("/api/v1/studio/clips/clip_da_tarefa_a.mp4").status_code == 404
    assert (pasta_a / "clip_da_tarefa_a.mp4").is_file()


def test_renderizadores_passam_a_gravar_na_pasta_da_tarefa_nova():
    nova = client.post("/api/v1/studio/tasks/new").json()
    esperado = app_mod.pipeline_runner.output_dir
    assert esperado.name == nova["task_id"]
    assert app_mod.pipeline_runner.render_adapter.output_dir == esperado
    assert app_mod.pipeline_runner.comparison_renderer.output_dir == esperado


def test_nova_tarefa_recusada_com_live_em_andamento(monkeypatch):
    monkeypatch.setattr(app_mod.live_manager, "reset_session", lambda: False)
    antes = client.get("/api/v1/studio/tasks/current").json()["task_id"]
    r = client.post("/api/v1/studio/tasks/new")
    assert r.status_code == 409
    assert client.get("/api/v1/studio/tasks/current").json()["task_id"] == antes


def test_pastas_de_tarefa_vazias_sao_removidas_no_inicio(tmp_path, monkeypatch):
    monkeypatch.setattr(app_mod, "CLIPS_ROOT", tmp_path)
    vazia = tmp_path / "tarefa_20200101_000000_aaaaaa"
    (vazia / "_previews").mkdir(parents=True)
    com_corte = tmp_path / "tarefa_20200101_000001_bbbbbb"
    com_corte.mkdir()
    (com_corte / "clip_x.mp4").write_bytes(b"\x00")
    solto = tmp_path / "clip_legado.mp4"
    solto.write_bytes(b"\x00")
    app_mod._limpar_pastas_de_tarefa_vazias()
    assert not vazia.exists()
    assert com_corte.exists() and solto.exists()