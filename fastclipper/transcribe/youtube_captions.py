"""
Extração e parsing de legendas automáticas/manuais do YouTube no formato ``json3``.

Ideia originada no projeto NeonClipping (github.com/iamajmeena/neonclipping,
licença MIT, arquivo ``captions_yt.py``): aproveitar as legendas com tempo por
palavra já disponíveis nos metadados do YouTube para evitar carregar o Whisper
quando houver faixa ``json3`` válida. Reimplementado do zero no padrão do
Fast Clipper usando apenas biblioteca padrão.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastclipper.subtitles.models import WordTiming

logger = logging.getLogger(__name__)

_BRACKET_TAG_RE = re.compile(r"^\s*\[[^\]]+\]\s*$")
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _pick_json3(entries: Any, lang: str, source: str) -> Optional[Dict[str, Any]]:
    if not isinstance(entries, list):
        return None
    for item in entries:
        if isinstance(item, dict) and item.get("ext") == "json3" and item.get("url"):
            return {
                "url": str(item["url"]),
                "ext": "json3",
                "lang": lang,
                "source": source,
            }
    return None


def select_caption_track(info: Dict[str, Any], idioma: Optional[str]) -> Optional[Dict[str, Any]]:
    """Seleciona a melhor faixa ``json3`` nos metadados retornados pelo yt-dlp.

    Ordem de preferência em ``info["automatic_captions"]``:
    1. ``"<idioma>-orig"``
    2. ``"<idioma>"``
    3. A única chave terminada em ``"-orig"`` (quando houver exatamente uma)
    4. ``"pt-orig"``
    5. ``"en-orig"``

    Sem legenda automática válida, recorre à faixa manual em ``info["subtitles"]``
    no idioma informado (ou ``info["language"]``). Aceita apenas ``ext == "json3"``.
    """
    if not isinstance(info, dict):
        return None

    lang_norm = (idioma or info.get("language") or "").strip().lower()
    lang_base = lang_norm.split("-")[0] if lang_norm else ""

    auto_caps = info.get("automatic_captions")
    if isinstance(auto_caps, dict) and auto_caps:
        prioridade: List[str] = []
        if lang_norm:
            prioridade.append(f"{lang_norm}-orig")
            prioridade.append(lang_norm)
        if lang_base and lang_base != lang_norm:
            prioridade.append(f"{lang_base}-orig")
            prioridade.append(lang_base)

        for chave in prioridade:
            found = _pick_json3(auto_caps.get(chave), chave, "automatic_captions")
            if found:
                return found

        # Única chave terminada em "-orig"
        orig_keys = [
            k for k in auto_caps.keys()
            if isinstance(k, str) and k.endswith("-orig")
        ]
        if len(orig_keys) == 1:
            found = _pick_json3(auto_caps.get(orig_keys[0]), orig_keys[0], "automatic_captions")
            if found:
                return found

        for fallback_key in ("pt-orig", "en-orig"):
            found = _pick_json3(auto_caps.get(fallback_key), fallback_key, "automatic_captions")
            if found:
                return found

    # Fallback para legendas manuais em info["subtitles"]
    subtitles = info.get("subtitles")
    if isinstance(subtitles, dict) and subtitles and lang_norm:
        cand_keys = [lang_norm]
        if lang_base and lang_base != lang_norm:
            cand_keys.append(lang_base)
        for chave in cand_keys:
            found = _pick_json3(subtitles.get(chave), chave, "subtitles")
            if found:
                return found
        # Prefixo compatível (ex.: "pt" casa "pt-BR")
        for chave, entries in subtitles.items():
            if isinstance(chave, str) and lang_base and chave.lower().startswith(f"{lang_base}-"):
                found = _pick_json3(entries, chave, "subtitles")
                if found:
                    return found

    return None


def parse_json3(data: Dict[str, Any], offset_s: float = 0.0) -> List[WordTiming]:
    """Converte um payload ``json3`` do YouTube em lista de ``WordTiming``.

    - início da palavra = ``tStartMs + tOffsetMs``
    - fim = início da próxima palavra do mesmo evento, ou ``tStartMs + dDurationMs``
    - descarta segmentos vazios, ``"\\n"`` e marcações entre colchetes (ex.: ``[Música]``)
    - subtrai ``offset_s`` e descarta palavras com tempo inicial negativo
    """
    if not isinstance(data, dict):
        return []

    events = data.get("events")
    if not isinstance(events, list):
        return []

    palavras: List[WordTiming] = []
    offset_val = float(offset_s or 0.0)

    for ev in events:
        if not isinstance(ev, dict):
            continue
        t_start_ms = ev.get("tStartMs")
        segs = ev.get("segs")
        if t_start_ms is None or not isinstance(segs, list) or not segs:
            continue

        try:
            ev_start_ms = float(t_start_ms)
        except (TypeError, ValueError):
            continue

        d_dur_raw = ev.get("dDurationMs")
        try:
            ev_end_ms = ev_start_ms + max(0.0, float(d_dur_raw)) if d_dur_raw is not None else ev_start_ms
        except (TypeError, ValueError):
            ev_end_ms = ev_start_ms

        brutos: List[tuple[float, str]] = []
        for seg in segs:
            if not isinstance(seg, dict):
                continue
            utf8 = seg.get("utf8")
            if not isinstance(utf8, str):
                continue
            texto = utf8.replace("\n", " ").strip()
            if not texto or _BRACKET_TAG_RE.match(texto):
                continue
            off_raw = seg.get("tOffsetMs", 0)
            try:
                seg_start_ms = ev_start_ms + max(0.0, float(off_raw or 0.0))
            except (TypeError, ValueError):
                seg_start_ms = ev_start_ms
            brutos.append((seg_start_ms, texto))

        total_brutos = len(brutos)
        for idx, (seg_start_ms, texto) in enumerate(brutos):
            if idx + 1 < total_brutos:
                seg_end_ms = max(seg_start_ms, brutos[idx + 1][0])
            else:
                seg_end_ms = max(seg_start_ms, ev_end_ms)

            tokens = [tok for tok in texto.split() if tok and not _BRACKET_TAG_RE.match(tok)]
            if not tokens:
                continue

            if len(tokens) == 1:
                ini_s = (seg_start_ms / 1000.0) - offset_val
                fim_s = max(ini_s, (seg_end_ms / 1000.0) - offset_val)
                if ini_s >= 0.0:
                    palavras.append(WordTiming(word=tokens[0], start_s=round(ini_s, 3), end_s=round(fim_s, 3)))
            else:
                passo_ms = max(0.0, seg_end_ms - seg_start_ms) / len(tokens)
                for j, tok in enumerate(tokens):
                    tok_ini_s = ((seg_start_ms + j * passo_ms) / 1000.0) - offset_val
                    tok_fim_s = max(tok_ini_s, ((seg_start_ms + (j + 1) * passo_ms) / 1000.0) - offset_val)
                    if tok_ini_s >= 0.0:
                        palavras.append(WordTiming(word=tok, start_s=round(tok_ini_s, 3), end_s=round(tok_fim_s, 3)))

    palavras.sort(key=lambda w: (w.start_s, w.end_s))
    return palavras


def _host_permitido(host: str) -> bool:
    host = (host or "").lower().rstrip(".")
    return host in ("youtube.com", "www.youtube.com") or host.endswith(".googlevideo.com")


def url_legenda_permitida(url: str) -> bool:
    """Só aceita https para youtube.com/www.youtube.com/*.googlevideo.com (sem credenciais)."""
    try:
        partes = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if partes.scheme != "https" or partes.username or partes.password:
        return False
    return _host_permitido(partes.hostname or "")


class _SemRedirecionamentoForaDaLista(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not url_legenda_permitida(newurl):
            raise urllib.error.URLError(f"redirecionamento bloqueado: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch_youtube_words(
    url_faixa: str,
    timeout_s: float = 30.0,
    max_bytes: int = 40_000_000,
) -> Optional[List[WordTiming]]:
    """Baixa e converte a faixa ``json3`` do YouTube. Nunca levanta exceção."""
    if not url_faixa or not isinstance(url_faixa, str):
        return None
    if not url_legenda_permitida(url_faixa):
        logger.warning("URL de legendas rejeitada (fora da lista permitida): %s", url_faixa)
        return None
    try:
        abridor = urllib.request.build_opener(_SemRedirecionamentoForaDaLista())
        req = urllib.request.Request(
            url_faixa,
            headers={"User-Agent": _USER_AGENT, "Accept": "application/json"},
        )
        with abridor.open(req, timeout=timeout_s) as resp:
            raw = resp.read(max_bytes + 1)
        if len(raw) > max_bytes:
            logger.warning("Faixa de legendas do YouTube excedeu o limite de %d bytes.", max_bytes)
            return None
        payload = json.loads(raw.decode("utf-8"))
        return parse_json3(payload)
    except Exception as exc:
        logger.warning("Falha ao baixar/interpretar legendas do YouTube (%s): %s", url_faixa, exc)
        return None


def caption_meta_path(video_path: Path) -> Path:
    """Retorna o caminho do sidecar JSON com metadados de legendas do YouTube."""
    p = Path(video_path)
    return p.with_name(f"{p.name}.captions_meta.json")


def save_caption_meta(
    video_path: Path,
    origin_url: Optional[str],
    caption_url: Optional[str],
    caption_lang: Optional[str],
    caption_source: Optional[str] = None,
) -> Path:
    """Persiste os metadados de legenda ao lado do arquivo baixado."""
    meta_file = caption_meta_path(video_path)
    payload = {
        "origin_url": origin_url,
        "caption_url": caption_url,
        "caption_lang": caption_lang,
        "caption_source": caption_source,
    }
    meta_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return meta_file


def load_caption_meta(video_path: Path) -> Optional[Dict[str, Any]]:
    """Carrega o sidecar de metadados de legenda, se existir."""
    meta_file = caption_meta_path(video_path)
    if not meta_file.is_file():
        return None
    try:
        data = json.loads(meta_file.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.warning("Falha ao ler metadados de legenda em %s: %s", meta_file, exc)
        return None
