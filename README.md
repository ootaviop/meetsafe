# meetsafe

Transcrição e sumarização de reuniões para Linux — local, privado, sem enviar áudio para nenhum servidor.

Pressione `Alt+M` para iniciar a gravação, pressione de novo para parar. O arquivo de notas é salvo em `~/meetsafe/YYYY-MM-DD_HH-MM.md` com tópicos, decisões, action items e transcrição completa com identificação de quem falou.

---

## Para dar continuidade ao projeto

Siga estes passos na ordem para colocar o meetsafe em funcionamento:

**Passo 1 — Criar conta e aceitar licença no HuggingFace**
1. Crie uma conta em https://huggingface.co (se ainda não tiver)
2. Acesse https://huggingface.co/pyannote/speaker-diarization-3.1 e clique em **"Accept"** para aceitar a licença do modelo de diarização (necessário uma única vez)
3. Gere um token de acesso em https://huggingface.co/settings/tokens → **New token** → tipo **Read** → copie o token (começa com `hf_...`)

**Passo 2 — Rodar o setup**
```bash
cd ~/Dev/meetsafe
bash setup.sh
```
> ⚠️ Vai demorar bastante (PyTorch ~2 GB + modelo LLM ~4.7 GB). Deixe rodar até o fim.

**Passo 3 — Configurar o token HuggingFace no serviço**
```bash
systemctl --user edit meetsafe
```
Adicione no arquivo que abrir:
```ini
[Service]
Environment=MEETSAFE_HF_TOKEN=hf_SEU_TOKEN_AQUI
```
Salve e feche.

**Passo 4 — Iniciar o serviço**
```bash
systemctl --user start meetsafe
systemctl --user status meetsafe
```

**Passo 5 — Testar**
1. Abra uma videochamada qualquer
2. Pressione `Alt+M` → beep agudo → comece a reunião
3. Pressione `Alt+M` de novo para parar → aguarde o processamento
4. Abra `~/meetsafe/` e veja o arquivo `.md` gerado

---

## Como funciona

O meetsafe captura o áudio em dois níveis simultâneos:

- **Microfone** — o que você fala
- **Monitor do sistema** — o que os outros falam (via PipeWire/PulseAudio)

Funciona com qualquer app de videochamada (Teams, Zoom, Meet, Discord) porque captura o áudio antes de qualquer aplicação.

A cada 5 minutos, o áudio acumulado passa por:
1. **Whisper** — transcrição com timestamps
2. **pyannote.audio** — identificação dos speakers (Speaker 1, Speaker 2…)
3. **llama.cpp** — atualização incremental das notas estruturadas

Ao parar, o arquivo Markdown final é salvo.

---

## Pré-requisitos

Antes de instalar:

1. Crie uma conta em [huggingface.co](https://huggingface.co)
2. Aceite a licença do modelo de diarização: [pyannote/speaker-diarization-3.1](https://huggingface.co/pyannote/speaker-diarization-3.1)
3. Gere um token de acesso em [huggingface.co/settings/tokens](https://huggingface.co/settings/tokens)

---

## Instalação

```bash
cd ~/Dev/meetsafe
bash setup.sh
```

O script instala dependências, baixa os modelos e configura o serviço systemd.
Após o setup, configure o token HuggingFace:

```bash
systemctl --user edit meetsafe
```

Adicione:
```ini
[Service]
Environment=MEETSAFE_HF_TOKEN=hf_xxxx
```

Depois:
```bash
systemctl --user restart meetsafe
```

---

## Como usar

1. Pressione `Alt+M` → beep agudo → comece a reunião
2. A cada 5 minutos, o áudio é transcrito em background (indicador laranja ⏳)
3. Pressione `Alt+M` de novo para parar → beep grave → arquivo gerado

O arquivo fica em `~/meetsafe/YYYY-MM-DD_HH-MM.md`.

---

## Iniciar / parar o serviço

```bash
systemctl --user start meetsafe
systemctl --user stop meetsafe
systemctl --user status meetsafe
journalctl --user -u meetsafe -f
```

---

## Configurações

| Variável | Padrão | Descrição |
|---|---|---|
| `MEETSAFE_MOD` | `KEY_LEFTALT,KEY_RIGHTALT` | Modificadores da hotkey |
| `MEETSAFE_KEY` | `KEY_M` | Tecla principal |
| `MEETSAFE_MODEL` | `base` | Modelo Whisper |
| `MEETSAFE_LANG` | `pt` | Idioma (`pt`, `en`, `auto`) |
| `MEETSAFE_PROMPT` | — | Prompt inicial para o Whisper |
| `MEETSAFE_HF_TOKEN` | — | Token HuggingFace (obrigatório) |
| `MEETSAFE_LLM` | `~/.local/share/meetsafe/models/...gguf` | Path do modelo GGUF |
| `MEETSAFE_CHUNK_MINS` | `5` | Intervalo entre processamentos |
| `MEETSAFE_OUTPUT_DIR` | `~/meetsafe` | Pasta de saída |

Para tornar permanente:
```bash
systemctl --user edit meetsafe
```

```ini
[Service]
Environment=MEETSAFE_HF_TOKEN=hf_xxxx
Environment=MEETSAFE_MODEL=small
Environment=MEETSAFE_CHUNK_MINS=3
```

---

## Modelos Whisper suportados

| Modelo | Tamanho | Qualidade |
|---|---|---|
| `tiny` | ~39 MB | Básica |
| `base` | ~74 MB | Boa (padrão) |
| `small` | ~244 MB | Ótima |
| `medium` | ~769 MB | Excelente |
| `large-v3-turbo` | ~809 MB | Máxima |

---

## Funcionamento sem dependências opcionais

| Dependência | Se ausente |
|---|---|
| `MEETSAFE_HF_TOKEN` | Diarização desativada — todos os trechos ficam como "Speaker" |
| Modelo GGUF | Sumarização desativada — apenas transcrição é salva |
| `python3-tk` | Indicador visual desativado — resto funciona normalmente |

---

## Problemas comuns

### "Nenhum teclado encontrado"
Faça logout e login após o setup (necessário para o grupo `input` entrar em vigor).

### Diarização não funciona
Verifique se `MEETSAFE_HF_TOKEN` está configurado e se a licença foi aceita em huggingface.co.

### O áudio dos outros não aparece na transcrição
Verifique o monitor source: `journalctl --user -u meetsafe -n 5` mostra qual source está sendo usada.
