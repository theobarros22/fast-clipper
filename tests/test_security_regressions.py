from fastapi.testclient import TestClient

from fastclipper.api.app import app


def test_origem_local_de_outra_porta_nao_pode_modificar_configuracao():
    client = TestClient(app, base_url="http://localhost:8000")
    response = client.post(
        "/api/v1/social/kill-switch",
        headers={"Origin": "http://localhost:9999"},
        json={"active": True},
    )
    assert response.status_code == 403


def test_cofre_prototipo_recusa_token_real():
    client = TestClient(app)
    response = client.post(
        "/api/v1/social/accounts",
        json={"platform": "youtube_shorts", "account_name": "teste", "access_token": "token-de-teste"},
    )
    assert response.status_code == 503
