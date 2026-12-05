"""Calibração do léxico de exclamações (H3) — fala normal não pode saturar."""
from fastclipper.signals.exclamations import phrase_hits, window_score, word_weight
from fastclipper.subtitles.models import WordTiming


def _seq(textos, passo=0.4, inicio=0.0):
    return [WordTiming(word=w, start_s=inicio + i * passo, end_s=inicio + i * passo + 0.3) for i, w in enumerate(textos)]


def test_fala_normal_nao_satura():
    frase = ("então aí a gente foi lá mano e aí ele falou que ia ver nossa a gente "
             "bateu um papo aí depois aí voltou pra casa e aí dormiu").split()
    palavras = _seq(frase)
    fim = palavras[-1].end_s + 1
    assert window_score(palavras, 0.0, max(15.0, fim)) < 0.3


def test_paragrafo_de_grito_pontua_alto():
    gritos = "caraca! meu deus! não acredito! socorro! corre! corre! atira! ai! ai!".split()
    palavras = _seq(gritos, passo=0.25)
    assert window_score(palavras, 0.0, 4.0) > 0.7


def test_ai_com_acento_nunca_pontua():
    assert word_weight("aí") == 0.0
    assert word_weight("Aí,") == 0.0
    assert phrase_hits(_seq(["aí", "aí", "aí"])) == []


def test_ai_sem_acento_so_alongado_ou_exclamado():
    assert word_weight("ai") == 0.0
    assert word_weight("aii") > 0.0
    assert word_weight("ai!") > 0.0


def test_bateu_vale_1():
    assert word_weight("bateu") == 1.0


def test_interjeicoes_fracas_tem_teto_por_janela():
    palavras = _seq(["mano", "vei", "nossa", "eita", "opa", "uau", "wow"], passo=0.3)
    # 7 interjeições x 0.7 = 4.9 sem teto; com teto 1.4 => 1.4 / (10*0.6)
    assert window_score(palavras, 0.0, 10.0) <= round(1.4 / 6.0, 4) + 1e-6


def test_repeticao_espalhada_nao_fica_limitada_pelo_teto_curto():
    # "corre" a cada 5 s, 10 vezes: nenhuma repetição está dentro de 1,5 s da anterior
    palavras = [WordTiming(word="corre", start_s=i * 5.0, end_s=i * 5.0 + 0.3) for i in range(10)]
    total_espalhado = sum(h[3] for h in phrase_hits(palavras))
    juntas = _seq(["corre"] * 10, passo=0.4)
    total_juntas = sum(h[3] for h in phrase_hits(juntas))
    assert total_espalhado > 3 * 2.0
    assert total_juntas <= 3 * 2.0 + 1e-6
