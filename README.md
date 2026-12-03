<div align="center">
  <img src="assets/fastclipper.png" alt="Fast Clipper Logo" width="110" />
  <h1>Fast Clipper</h1>
  <p><strong>Estúdio local-first de clipping 9:16 para lives, tela e VODs — com layout empilhado, troca dinâmica de cena (0-flash) e aprovação humana.</strong></p>
  <p>
    <a href="#português">Português</a> ·
    <a href="#english">English</a> ·
    <a href="docs/EVOLUCAO.md">Evolução &amp; Prints</a> ·
    <a href="#arquitetura-e-pipeline">Arquitetura</a> ·
    <a href="#enquadramento-916-e-troca-dinâmica-de-cena">Layout 9:16</a> ·
    <a href="#como-executar">Como executar</a>
  </p>
  <p>
    <img src="https://img.shields.io/badge/Python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+" />
    <img src="https://img.shields.io/badge/FastAPI-Studio%20Local-009688?style=flat-square&logo=fastapi&logoColor=white" alt="FastAPI" />
    <img src="https://img.shields.io/badge/FFmpeg-Single--Pass%209%3A16-007808?style=flat-square&logo=ffmpeg&logoColor=white" alt="FFmpeg" />
    <img src="https://img.shields.io/badge/Hardware-CUDA%20%2F%20NVENC%20%2F%20CPU-76B900?style=flat-square&logo=nvidia&logoColor=white" alt="CUDA / NVENC / CPU" />
  </p>
</div>

<p align="center">
  <img src="docs/images/studio-vice.png" alt="Fast Clipper Studio — Interface Local (Tema Vice)" width="100%" />
</p>

---

## Português

O **Fast Clipper** é um estúdio local de corte e edição vertical (**9:16** e **16:9**) pensado para criadores, editores e equipes transformarem **transmissões ao vivo**, **captura de tela** e **VODs** em clipes prontos para publicação — mantendo o controle editorial e a revisão humana.

### Principais recursos

- **Central de Clipping Ao Vivo (YouTube, X/Twitter, Twitch, Kick e Captura de Tela):**
  - Buffer circular contínuo com trava de segmentos aprovados antes da fila de renderização (evita perda de trecho quando o buffer rotaciona).
  - Corte instantâneo (`M`), marcação com janela posterior (`+15s` cancelável), auto-clip por picos de áudio ou palavras-chave (*Renderizar direto* ou *Apenas sugerir*) e replay do buffer para ajuste fino (`I`/`O`).
  - **Gravar tela como fonte** (`ddagrab` / `gdigrab` no Windows e `x11grab` no Linux) com o mesmo fluxo de buffer, atalhos e replay de uma live.
- **Enquadramento 9:16 com Facecam, HUD protegido e Troca Dinâmica de Cena:**
  - **Empilhado (`Stacked`)**: facecam no topo (`720px`) + gameplay na base (`1200px`), preservando rosto e HUD.
  - **Presets salvos por canal** (`LayoutConfigStore` / SQLite) com retângulos de `facecam_rect`, `gameplay_rect` e zonas protegidas de HUD.
  - **Troca dinâmica de cena (`Stacked ↔ Solo`) em passo único no FFmpeg:** detecta trocas de cena com precisão exata de PTS (`relative_pts_s`), checa via **YuNet ONNX** se o rosto continua na facecam fixa e alterna automaticamente para câmera cheia centralizada no rosto (*Just Chatting*) — validado frame a frame em **29.97 fps (`0-flash`)**.
  - **Solo 9:16** (alinhamento esquerda/centro/direita ou prioridade facial / falante ativo) e **Encaixar 16:9 (`blur_fit`)**.
- **Transcrição, legendas e empacotamento local:**
  - Transcrição via `faster-whisper` (GPU CUDA ou fallback CPU) ou legendas do YouTube (`json3`), legendas ASS animadas (`Viral Bounce`, `Minimal Clean`, `Cinema Editorial`), exportação **SRT + WebVTT (`.vtt`)**, normalização `-14 LUFS`, marca d'água `@canal` e pacotes `.zip` prontos para publicação.
- **OBS WebSocket v5, Download em 2 Etapas e Chat da Live:**
  - Conexão nativa **OBS WebSocket v5** (troca de cena exata em tempo real), **download inteligente em 2 etapas** (só áudio primeiro + só os trechos escolhidos em 1080p) e **leitor de chat ao vivo** (Twitch IRC anônimo + YouTube alimentando `ChatSpikeDetector` com recuo antes do pico).
- **Piloto Automático com fila de aprovação humana (`/aprovacao`) e aprendizado de pesos:**
  - Monitora canais autorizados ou pasta de entrada, aprende com suas aprovações/rejeições (`weights.json`) e só publica após aprovação humana.

> Veja a linha do tempo completa com prints antes/depois e vídeo demonstrativo em **[docs/EVOLUCAO.md](docs/EVOLUCAO.md)** (ou assista direto ao clipe demo: [docs/media/fastclipper-demo-9x16.mp4](docs/media/fastclipper-demo-9x16.mp4)).

---

### Enquadramento 9:16 e Troca Dinâmica de Cena

<p align="center">
  <img src="docs/images/exemplo-antes-depois.jpg" alt="Teste real: origem 16:9 com facecam detectada pelo YuNet → saída 9:16 Stacked" width="100%" />
</p>

<p align="center">
  <img src="docs/images/exemplo-corte-9x16.gif" alt="Prévia animada do corte 9:16 gerado pelo Fast Clipper" width="280" />
</p>

<p align="center">
  <sub>Teste real executado no Fast Clipper: detecção automática de facecam via YuNet ONNX (<code>190, 155, 270×276</code>) + renderização <code>1080×1920</code> em passo único no FFmpeg (<code>-14 LUFS</code>).</sub>
</p>

<p align="center">
  <img src="docs/images/layout-dinamico.svg" alt="Diagrama do enquadramento 9:16 com troca dinâmica de cena (Stacked ↔ Solo)" width="100%" />
</p>

| Modo | Resolução | Quando usar | Destaque técnico |
| --- | --- | --- | --- |
| **Empilhado (`stacked`)** | `1080×1920` (`720px` + `1200px`) | Gameplay com facecam fixa | Preserva rosto + gameplay + zonas de HUD por canal |
| **Troca Dinâmica (`dynamic_scene_switch`)** | `1080×1920` (passo único) | VODs/lives que alternam Gameplay ↔ Just Chatting | Precisão exata de PTS (`0-flash` em 29.97 fps) + `setsar=1` |
| **Solo (`solo`)** | `1080×1920` | Câmera cheia, podcasts, entrevistas | Prioridade facial (YuNet ONNX) e foco em falante ativo |
| **Encaixar 16:9 (`blur_fit`)** | `1080×1920` | Cenas panorâmicas sem corte lateral | Vídeo 16:9 central sobre fundo desfocado |

---

### Arquitetura e Pipeline

```mermaid
flowchart LR
    A["Fontes\nLive URL · Captura de Tela · VOD"] --> B["Ingestão & Buffer Circular\nSegmentos fMP4 + Trava por corte"]
    B --> C["Transcrição & Sinais\nWhisper · Picos de Áudio · YuNet"]
    C --> D["Planejamento de Layout 9:16\nPresets/Canal · SceneDetector (PTS exato)"]
    D --> E["Render FFmpeg Passo Único\nStacked ↔ Solo · Legendas ASS · -14 LUFS"]
    E --> F["Revisão Humana\nStudio Local · Fila /aprovacao · Pacote .zip"]
```

---

### Como executar

#### Windows (1 clique)
- Execute `iniciar.bat` (ou `dist\FastClipper\FastClipper.exe`), ou crie o atalho na Área de Trabalho com `criar_atalho_na_area_de_trabalho.bat`.
- Para encerrar o servidor em segundo plano, execute `parar.bat`.

#### Ambiente de desenvolvimento e testes

```bash
pip install -e ".[dev,transcribe]"
python tests/fixtures/gerar_midia_sintetica.py
python -m pytest -q
python -m fastclipper.desktop_entry   # abre o Studio em http://127.0.0.1:8000
```

Para recompilar o executável standalone Windows (`dist/FastClipper/FastClipper.exe`):

```bash
python tools/build_exe.py --skip-tests
```

### Participe

Contribuições são bem-vindas em processamento de vídeo, FFmpeg, Python, análise de cenas, acessibilidade, interface, testes e documentação. Antes de iniciar uma mudança grande, abra uma issue para alinharmos escopo e compatibilidade.

Leia o [plano de produto e arquitetura](docs/plano-fast-clipper.md) e a [licença](LICENSE.md). **A licença atual é personalizada e não comercial; não é uma licença open source aprovada pela OSI.**

Use somente conteúdo próprio ou autorizado. Não envie vídeos privados, credenciais ou dados pessoais ao repositório. O Fast Clipper é independente e não é afiliado à Rockstar Games ou à Take-Two Interactive.

---

## English

**Fast Clipper** is a local-first **9:16 / 16:9** video clipping studio built to help creators, editors, and teams turn **live streams**, **screen recordings**, and **VODs** into publish-ready vertical clips — while keeping editorial control and human review.

### What works today

- **Live Clipping Hub (YouTube, X/Twitter, Twitch, Kick & Screen Capture):**
  - Rolling circular buffer with per-cut segment locking before the render queue so approved clips don't lose segments while waiting for a render slot.
  - Instant clip (`M`), forward-window bookmark (`+15s`, cancellable), audio/keyword auto-clip (*Auto-render* or *Suggest for human approval*), and buffer replay for fine `I`/`O` trimming.
  - **Screen capture as a live source** (`ddagrab`/`gdigrab` on Windows, `x11grab` on Linux) sharing the exact same buffer and replay workflow.
- **9:16 Framing, Per-Channel Presets & Dynamic Scene Switching:**
  - **Stacked (`stacked`)** 1080×1920 layout (`720px` facecam on top + `1200px` gameplay below) with per-channel saved `facecam_rect`, `gameplay_rect`, and **protected HUD zones**.
  - **Frame-exact mid-clip layout switching (`Stacked ↔ Solo`):** `SceneDetector` preserves exact `showinfo` `relative_pts_s`, checks via **YuNet ONNX** whether the face stays inside the saved corner `facecam_rect` or expanded into full-cam (*Just Chatting*), and renders a single-pass FFmpeg filter graph — regression-tested frame-by-frame at **29.97 fps with 0 flash frames**.
  - **Solo 9:16** (left/center/right or face-priority / active speaker) and **Blur Fit (`blur_fit`)**.
- **Local Transcription, Subtitles & Packaging:**
  - `faster-whisper` (CUDA GPU or CPU fallback), animated ASS caption presets (`Viral Bounce`, `Minimal Clean`, `Cinema Editorial`), `-14 LUFS` loudness normalization, `@handle` watermark, and `.zip` export bundles (`.mp4` + `.srt` + `capa.jpg` + social copy).
- **Autopilot with Human Approval Queue (`/aprovacao`):**
  - Watches authorized channels or an inbox folder, renders candidates, and only publishes after explicit human approval.

### Real-World Output (Before → After)

<p align="center">
  <img src="docs/images/exemplo-antes-depois.jpg" alt="Real test: 16:9 gameplay + YuNet detected facecam → 9:16 Stacked output" width="100%" />
</p>

### Quick start (Dev)

```bash
pip install -e ".[dev,transcribe]"
python tests/fixtures/gerar_midia_sintetica.py
python -m pytest -q
python -m fastclipper.desktop_entry   # opens Studio at http://127.0.0.1:8000
```

### Contribute

Contributions are welcome in FFmpeg pipelines, Python, scene/audio analysis, UI/accessibility, tests, and documentation. Open an issue to discuss larger changes first.

See the [product and architecture plan](docs/plano-fast-clipper.md) and [license](LICENSE.md). **The current license is a custom noncommercial license, not an OSI-approved open-source license.**

Use only content you own or are authorized to clip. Do not commit private videos, credentials, or personal data. Fast Clipper is independent and not affiliated with Rockstar Games or Take-Two Interactive.
