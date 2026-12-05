"""
Léxico de exclamações e expressões de empolgação em PT-BR e EN.

Ideia originada no projeto NeonClipping (github.com/iamajmeena/neonclipping,
licença MIT, arquivo ``excite.py``): pontuar palavras e expressões que o
criador/streamer grita durante a transmissão como sinal de momento de destaque.
Reimplementado do zero no padrão do Fast Clipper usando apenas biblioteca padrão.
"""

from __future__ import annotations

import math
import re
import unicodedata
from typing import Dict, List, Pattern, Tuple

from fastclipper.subtitles.models import WordTiming

# Expressões multi-palavra (até 4 tokens), avaliadas da maior para a menor janela.
_MULTI_PATTERNS: List[Tuple[str, Pattern[str], float]] = [
    # Espanto (peso 3.0)
    ("puta_que_pariu", re.compile(r"^puta que pariu+$"), 3.0),
    ("meu_deus", re.compile(r"^meu deus+$"), 3.0),
    ("nao_acredito", re.compile(r"^nao acredito+$"), 3.0),
    ("nossa_senhora", re.compile(r"^nossa senhora+$"), 3.0),
    ("oh_my_god", re.compile(r"^oh my god+$"), 3.0),
    ("no_way", re.compile(r"^no way+$"), 3.0),
    ("what_the", re.compile(r"^what the(?: hell| heck| fuck)?$"), 3.0),
    # Hype (peso 2.0)
    ("que_isso", re.compile(r"^que isso+$"), 2.0),
    ("clip_that", re.compile(r"^clip that$"), 2.0),
    ("lets_go", re.compile(r"^let'?s go+$"), 2.0),
    # Perigo e perseguição (peso 2.0)
    ("atras_de_voce", re.compile(r"^atras de voce$"), 2.0),
    ("watch_out", re.compile(r"^watch out$"), 2.0),
    ("look_out", re.compile(r"^look out$"), 2.0),
    ("behind_you", re.compile(r"^behind you$"), 2.0),
]

# Expressões de palavra única.
_SINGLE_PATTERNS: List[Tuple[str, Pattern[str], float]] = [
    # Espanto (peso 3.0)
    ("caraca", re.compile(r"^caraca+s?$"), 3.0),
    ("caralho", re.compile(r"^caralho+$"), 3.0),
    ("omg", re.compile(r"^omg+$"), 3.0),
    ("wtf", re.compile(r"^wtf+$"), 3.0),
    # Hype (peso 2.0)
    ("vamo", re.compile(r"^vamo+$"), 2.0),
    ("bora", re.compile(r"^bora+$"), 2.0),
    ("absurdo", re.compile(r"^absurdo+$"), 2.0),
    ("insano", re.compile(r"^insano+$"), 2.0),
    ("clipa", re.compile(r"^clipa+$"), 2.0),
    ("insane", re.compile(r"^insane$"), 2.0),
    ("clutch", re.compile(r"^clutch$"), 2.0),
    # Perigo e perseguição (peso 2.0)
    ("corre", re.compile(r"^corre+$"), 2.0),
    ("foge", re.compile(r"^foge+$"), 2.0),
    ("policia", re.compile(r"^policia$"), 2.0),
    ("cuidado", re.compile(r"^cuidado+$"), 2.0),
    ("atira", re.compile(r"^atira+$"), 2.0),
    ("morreu", re.compile(r"^morreu+$"), 2.0),
    ("explodiu", re.compile(r"^explodiu+$"), 2.0),
    ("bateu", re.compile(r"^bateu+$"), 1.0),
    ("run", re.compile(r"^run+$"), 2.0),
    ("police", re.compile(r"^police$"), 2.0),
    # Dor e susto (peso 2.0)
    ("socorro", re.compile(r"^socorro+$"), 2.0),
    ("aaa", re.compile(r"^a{3,}$"), 2.0),
    ("naooo", re.compile(r"^na+o{3,}$"), 2.0),
    # Interjeição fraca (peso 0.7)
    ("nossa", re.compile(r"^nossa+$"), 0.7),
    ("eita", re.compile(r"^eita+$"), 0.7),
    ("opa", re.compile(r"^opa+$"), 0.7),
    ("vish", re.compile(r"^vi+sh+$"), 0.7),
    ("uau", re.compile(r"^ua+u+$"), 0.7),
    ("wow", re.compile(r"^wo+w+$"), 0.7),
    ("oh", re.compile(r"^o+h+$"), 0.7),
    ("mano", re.compile(r"^mano+$"), 0.7),
    ("vei", re.compile(r"^ve+i+$"), 0.7),
]

_TRIM_PUNCT_RE = re.compile(r"^[^\w]+|[^\w]+$")

# Interjeições fracas: somadas por janela com teto (fala normal não satura o score).
_CHAVES_FRACAS = frozenset({"nossa", "eita", "opa", "vish", "uau", "wow", "oh", "mano", "vei"})
_TETO_FRACAS_JANELA = 1.4
# Repetição só acumula se ocorrer em até 1,5 s da anterior.
_JANELA_REPETICAO_S = 1.5
_AI_RE = re.compile(r"^(?:ai+|aiai+)$")
_AI_ALONGADO_RE = re.compile(r"^(?:aii+|aiai+)$")


def _normalizar_token(texto: str) -> str:
    """Converte para minúsculas sem acento (NFD) e remove pontuação das bordas."""
    nfd = unicodedata.normalize("NFD", texto or "")
    sem_acento = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    limpo = _TRIM_PUNCT_RE.sub("", sem_acento.strip().lower())
    return limpo


def _match_ai(token_bruto: str, token_norm: str) -> Tuple[str, float] | None:
    """"aí" (com acento) é conjunção e nunca pontua; "ai" só vale alongado ou com '!'."""
    if not _AI_RE.match(token_norm):
        return None
    sem_bordas = _TRIM_PUNCT_RE.sub("", (token_bruto or "").strip().lower())
    if "í" in sem_bordas or "i\u0301" in sem_bordas:
        return None
    if _AI_ALONGADO_RE.match(token_norm) or (token_bruto or "").strip().endswith("!"):
        return "ai", 2.0
    return None


def _match_single(token_norm: str, token_bruto: str = "") -> Tuple[str, float] | None:
    if not token_norm:
        return None
    ai = _match_ai(token_bruto, token_norm)
    if ai:
        return ai
    for chave, pat, peso in _SINGLE_PATTERNS:
        if pat.match(token_norm):
            return chave, peso
    return None


def word_weight(palavra: str) -> float:
    """Retorna o peso de exclamação de uma palavra isolada (soma +1 se terminar com '!')."""
    bruta = (palavra or "").strip()
    if not bruta:
        return 0.0
    bonus_excl = 1.0 if bruta.endswith("!") else 0.0
    norm = _normalizar_token(bruta)
    matched = _match_single(norm, bruta)
    base = matched[1] if matched else 0.0
    return round(base + bonus_excl, 4)


def _hits_com_chave(palavras: List[WordTiming]) -> List[Tuple[float, float, str, float, str]]:
    """Núcleo da detecção: ``(start_s, end_s, trecho, peso, chave)``.

    Repetições da mesma expressão acumulam até 3x o peso base, mas só quando
    ocorrem em até 1,5 s da anterior; depois disso o acumulado reinicia.
    """
    if not palavras:
        return []

    tokens_norm = [_normalizar_token(w.word) for w in palavras]
    hits: List[Tuple[float, float, str, float, str]] = []
    acumulado_chave: Dict[str, float] = {}
    ultimo_fim_chave: Dict[str, float] = {}

    def _usado(chave: str, inicio: float) -> float:
        fim_ant = ultimo_fim_chave.get(chave)
        if fim_ant is not None and inicio - fim_ant > _JANELA_REPETICAO_S:
            acumulado_chave[chave] = 0.0
        return acumulado_chave.get(chave, 0.0)

    i = 0
    total = len(palavras)
    while i < total:
        casou_multi = False
        for jan in range(min(4, total - i), 1, -1):
            trecho_norm = " ".join(t for t in tokens_norm[i : i + jan] if t)
            if not trecho_norm:
                continue
            for chave, pat, peso_base in _MULTI_PATTERNS:
                if pat.match(trecho_norm):
                    tem_excl = any((w.word or "").strip().endswith("!") for w in palavras[i : i + jan])
                    peso_bruto = peso_base + (1.0 if tem_excl else 0.0)
                    teto = 3.0 * peso_bruto
                    ini = float(palavras[i].start_s)
                    fim = float(palavras[i + jan - 1].end_s)
                    usado = _usado(chave, ini)
                    peso_efetivo = min(peso_bruto, max(0.0, teto - usado))
                    ultimo_fim_chave[chave] = fim
                    if peso_efetivo > 0.0:
                        acumulado_chave[chave] = usado + peso_efetivo
                        trecho_orig = " ".join(w.word for w in palavras[i : i + jan])
                        hits.append((ini, fim, trecho_orig, round(peso_efetivo, 4), chave))
                    i += jan
                    casou_multi = True
                    break
            if casou_multi:
                break

        if casou_multi:
            continue

        w = palavras[i]
        norm = tokens_norm[i]
        matched = _match_single(norm, w.word)
        tem_excl = (w.word or "").strip().endswith("!")
        if matched or tem_excl:
            chave = matched[0] if matched else f"excl_{norm}"
            peso_bruto = (matched[1] if matched else 0.0) + (1.0 if tem_excl else 0.0)
            teto = 3.0 * peso_bruto
            ini = float(w.start_s)
            fim = float(w.end_s)
            usado = _usado(chave, ini)
            peso_efetivo = min(peso_bruto, max(0.0, teto - usado))
            ultimo_fim_chave[chave] = fim
            if peso_efetivo > 0.0:
                acumulado_chave[chave] = usado + peso_efetivo
                hits.append((ini, fim, w.word, round(peso_efetivo, 4), chave))
        i += 1

    return hits


def phrase_hits(palavras: List[WordTiming]) -> List[Tuple[float, float, str, float]]:
    """Detecta palavras e expressões de até 4 tokens com seus intervalos e pesos.

    Retorna uma lista de tuplas ``(start_s, end_s, trecho_casado, peso)``.
    """
    return [(a, b, c, d) for a, b, c, d, _ in _hits_com_chave(palavras)]


def window_score(palavras: List[WordTiming], inicio_s: float, fim_s: float) -> float:
    """Pontuação normalizada (0..1) de exclamações dentro da janela [inicio_s, fim_s].

    Interjeições fracas (nossa, mano, vei...) somam no máximo 1,4 por janela.
    """
    duracao = float(fim_s) - float(inicio_s)
    if duracao <= 0.0 or not palavras:
        return 0.0

    recorte = [
        w for w in palavras
        if float(w.end_s) > inicio_s and float(w.start_s) < fim_s
    ]
    if not recorte:
        return 0.0

    hits = _hits_com_chave(recorte)
    if not hits:
        return 0.0

    fracas = sum(h[3] for h in hits if h[4] in _CHAVES_FRACAS)
    fortes = sum(h[3] for h in hits if h[4] not in _CHAVES_FRACAS)
    soma = fortes + min(fracas, _TETO_FRACAS_JANELA)
    return round(min(1.0, soma / (duracao * 0.6)), 4)


def per_second_signal(palavras: List[WordTiming], duracao_s: float) -> List[float]:
    """Gera série por segundo (com ``ceil(duracao_s)`` posições) no intervalo 0..1."""
    n_bins = max(0, math.ceil(float(duracao_s)))
    if n_bins == 0:
        return []
    return [
        window_score(palavras, float(sec), float(sec + 1))
        for sec in range(n_bins)
    ]
