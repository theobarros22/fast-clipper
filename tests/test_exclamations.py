from fastclipper.signals.exclamations import (
    per_second_signal,
    phrase_hits,
    window_score,
    word_weight,
)
from fastclipper.subtitles.models import WordTiming


def test_word_weight_isolated_accent_and_case():
    assert word_weight("Polícia") == 2.0
    assert word_weight("policia") == 2.0
    assert word_weight("CARACA") == 3.0
    assert word_weight("corre!") == 3.0  # 2.0 + 1.0 pelo '!'
    assert word_weight("Nossa") == 0.7
    assert word_weight("absurdo") == 2.0
    assert word_weight("computador") == 0.0


def test_phrase_hits_two_and_three_words_with_exact_bounds():
    palavras = [
        WordTiming("olha", 0.0, 0.3),
        WordTiming("Meu", 0.4, 0.7),
        WordTiming("Deus", 0.7, 1.1),
        WordTiming("isso", 1.2, 1.5),
        WordTiming("atrás", 2.0, 2.3),
        WordTiming("de", 2.3, 2.5),
        WordTiming("você!", 2.5, 3.0),
    ]
    hits = phrase_hits(palavras)
    assert len(hits) == 2

    s1, e1, t1, w1 = hits[0]
    assert s1 == 0.4 and e1 == 1.1
    assert t1 == "Meu Deus"
    assert w1 == 3.0

    s2, e2, t2, w2 = hits[1]
    assert s2 == 2.0 and e2 == 3.0
    assert t2 == "atrás de você!"
    assert w2 == 3.0  # 2.0 (Perigo) + 1.0 ('!')


def test_repetition_scores_higher_with_cap():
    uma = [WordTiming("corre", 0.0, 0.4)]
    tres = [
        WordTiming("corre", 0.0, 0.3),
        WordTiming("corre", 0.3, 0.6),
        WordTiming("corre", 0.6, 0.9),
    ]
    cinco = tres + [
        WordTiming("corre", 0.9, 1.2),
        WordTiming("corre", 1.2, 1.5),
    ]

    soma_uma = sum(h[3] for h in phrase_hits(uma))
    soma_tres = sum(h[3] for h in phrase_hits(tres))
    soma_cinco = sum(h[3] for h in phrase_hits(cinco))

    assert soma_uma == 2.0
    assert soma_tres > soma_uma
    assert soma_tres == 6.0
    assert soma_cinco == 6.0  # teto de 3x o peso base


def test_window_score_empty_and_saturated():
    assert window_score([], 0.0, 5.0) == 0.0

    gritos = [
        WordTiming("CARALHO!", 0.2, 0.6),
        WordTiming("MEU", 0.7, 0.9),
        WordTiming("DEUS!", 0.9, 1.3),
        WordTiming("SOCORRO!", 1.4, 1.9),
    ]
    score = window_score(gritos, 0.0, 2.0)
    assert 0.0 < score <= 1.0
    assert score == 1.0


def test_per_second_signal_length_and_peak_second():
    palavras = [
        WordTiming("estava", 0.1, 0.4),
        WordTiming("andando", 0.5, 0.9),
        WordTiming("de", 1.0, 1.2),
        WordTiming("boa", 1.3, 1.6),
        WordTiming("CARACA!", 2.2, 2.8),
        WordTiming("normal", 3.1, 3.6),
    ]
    sig = per_second_signal(palavras, 4.2)
    assert len(sig) == 5  # ceil(4.2)
    assert sig[0] == 0.0
    assert sig[1] == 0.0
    assert sig[2] > 0.0
    assert sig[3] == 0.0


def test_neutral_30_word_text_below_0_1():
    texto = (
        "hoje vamos falar sobre o mapa novo que chegou na atualizacao de sexta "
        "feira para testar os veiculos na estrada principal da cidade sem pressa "
        "nenhuma durante a transmissao inteira"
    ).split()
    assert len(texto) == 30
    palavras = [
        WordTiming(tok, i * 0.4, (i + 1) * 0.4)
        for i, tok in enumerate(texto)
    ]
    score = window_score(palavras, 0.0, 12.0)
    assert score < 0.1
