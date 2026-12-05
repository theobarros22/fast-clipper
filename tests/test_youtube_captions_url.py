"""Validação de URL em fetch_youtube_words (S2): só https em hosts do YouTube."""
import urllib.request

import pytest

from fastclipper.transcribe import youtube_captions as yc


@pytest.fixture
def sem_rede(monkeypatch):
    def _proibido(*a, **k):
        raise AssertionError("não deveria abrir conexão")
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", _proibido)
    monkeypatch.setattr(urllib.request, "urlopen", _proibido)


@pytest.mark.parametrize("url", [
    "file:///C:/Windows/win.ini",
    "http://127.0.0.1:8000/x",
    "https://exemplo.com/timedtext",
    "http://www.youtube.com/api/timedtext",
    "https://www.youtube.com.evil.com/api",
    "https://user:pw@www.youtube.com/api",
    "ftp://www.youtube.com/x",
])
def test_urls_invalidas_retornam_none_sem_conexao(url, sem_rede):
    assert yc.fetch_youtube_words(url) is None


@pytest.mark.parametrize("url", [
    "https://www.youtube.com/api/timedtext?v=abc",
    "https://youtube.com/api/timedtext?v=abc",
    "https://rr1---sn-abc.googlevideo.com/timedtext",
])
def test_urls_permitidas(url):
    assert yc.url_legenda_permitida(url)


def test_redirect_para_fora_da_lista_e_bloqueado():
    h = yc._SemRedirecionamentoForaDaLista()
    req = urllib.request.Request("https://www.youtube.com/api/timedtext")
    with pytest.raises(Exception):
        h.redirect_request(req, None, 302, "Found", {}, "http://127.0.0.1/segredo")
