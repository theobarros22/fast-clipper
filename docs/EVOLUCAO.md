# Evolução Visual e Técnica — Fast Clipper (Lote 1 + Lote 2)

Registro visual das principais entregas recentes do **Fast Clipper**, com capturas reais do Studio, comparativos antes/depois, prévia animada e vídeo demonstrativo gerado pelo pipeline.

---

## 1. Evolução da Interface — Studio Local (Antes → Depois: Tema Vice)

| Antes (Tema Padrão) | Depois (Tema Vice + Novo Ícone) |
| --- | --- |
| ![Studio Antes](images/evolucao-ui-antes.png) | ![Studio Depois - Tema Vice](images/studio-vice.png) |

- Nova identidade visual **Vice** (`studio.html` e `aprovacao.html`) + ícone 3D próprio (`assets/fastclipper.png` / `assets/fastclipper.ico`).
- Melhorias de layout e acessibilidade (`@media (hover: hover)`, `scroll-padding-block-end`, preview 9:16 responsivo e avisos de cobertura de buffer ao vivo).

---

## 2. Teste Real em Gameplay 16:9 → 9:16 Stacked (YuNet + FFmpeg Passo Único)

![Teste Real Antes e Depois](images/exemplo-antes-depois.jpg)

| Prévia Animada (9:16) | Frame do Pipeline Completo (Watermark + Barra de Progresso + `-14 LUFS`) |
| --- | --- |
| <img src="images/exemplo-corte-9x16.gif" width="280" alt="Prévia animada 9:16" /> | <img src="images/evolucao-corte-legendado.jpg" width="280" alt="Frame renderizado completo" /> |

- **Vídeo demonstrativo (10s, 1,1 MB, H.264 + AAC):** [docs/media/fastclipper-demo-9x16.mp4](media/fastclipper-demo-9x16.mp4)
- **Pipeline executado:** detecção automática de facecam (`YuNet ONNX` → `x=190, y=155, w=270, h=276`), transcrição local (`Whisper` PT-BR, 181 palavras), sugestão de momentos com snap de frase, verificação dinâmica de cena e renderização em passo único (`1080×1920`, `-14 LUFS`).

---

## 3. Troca Dinâmica de Cena (`Stacked ↔ Solo`) com 0-Flash em 29.97 fps

![Diagrama de Troca Dinâmica de Cena](images/layout-dinamico.svg)

- **Problema resolvido:** quando o streamer muda de *Gameplay* (facecam de canto) para *Just Chatting* (câmera cheia) no meio do clipe, layouts fixos cortavam o rosto ou mantinham a gameplay quebrada.
- **Solução:** `SceneDetector` preserva `relative_pts_s` exato do `showinfo` (precisão de 6 casas) e `LayoutEngine.build_segmented_filter_graph` alterna `Stacked ↔ Solo` em um único `-filter_complex` com `setsar=1`.
- **Prova automatizada:** `tests/test_dynamic_layout.py::test_corte_exato_no_frame_29_97fps_zero_flash` valida pixel a pixel todos os ~120 frames em **29.97 fps (`30000/1001`)** com **0 frames de flash**.

---

## 4. Resumo das Entregas Integradas na `main`

### Lote 1 (100% mesclado e validado)
- **H1** — Remoção do `mediapipe` sem uso (`pyproject.toml` mais limpo).
- **H2 + S1** — Guarda de memória livre + falha rápida (`HTTP 503` e `retryable=False` em `SQLiteTaskQueue` e `DurableTaskQueue`).
- **H3** — Léxico de exclamações PT-BR e EN (`fastclipper/signals/exclamations.py`).
- **S2** — Transcrição pelas legendas do YouTube (`json3`) com fallback automático para `faster-whisper`.
- **S3** — Aprendizado de pesos por regressão ridge a partir das aprovações do piloto (`data/autopilot/weights.json` + `GET /api/v1/autopilot/weights`).
- **S4** — Tema visual Vice + nova logo e ícone.

### Lote 2 (já implementado na `main`)
- **Buffer ao vivo robusto:** validação de cobertura (`get_coverage`) e trava de segmentos por `cut_id` antes da fila de renderização.
- **Troca dinâmica de cena (`Stacked ↔ Solo`, 0-flash)** + presets versionados por canal (`LayoutConfigStore`).
- **Ciclo completo no `MomentSuggester`:** léxico `H3` + pesos aprendidos `S3` + `signals_breakdown` estruturado.
- **OBS WebSocket v5 nativo** (100% stdlib, autenticação SHA-256 + `ObsSceneTimeline` para cortes exatos mesmo com stingers/crossfades).
- **Download inteligente em 2 etapas:** `download-audio` (só áudio para transcrever/sugerir) + `download-ranges` (só os trechos escolhidos em 1080p).
- **Leitor de chat da live:** Twitch IRC anônimo (`justinfan`, TLS) + YouTube (`pytchat` opcional) alimentando o `ChatSpikeDetector` com recuo automático antes do pico.
- **Legendas SRT + WebVTT (`.vtt`):** geradas em paralelo no `SubtitleEngine` e incluídas automaticamente no pacote `.zip` de exportação.
