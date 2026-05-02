#!/usr/bin/env bash
# setup.sh – instala o meetsafe e suas dependências
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$HOME/.local/share/meetsafe/venv"
MODELS_DIR="$HOME/.local/share/meetsafe/models"
BIN_DIR="$HOME/.local/bin"
SERVICE_DIR="$HOME/.config/systemd/user"

echo "╔══════════════════════════════════╗"
echo "║       meetsafe  setup            ║"
echo "╚══════════════════════════════════╝"
echo

# ── 1. pacotes do sistema ─────────────────────────────────────────────────────
echo "→ Instalando pacotes do sistema (sudo necessário) …"
sudo apt-get install -y --no-install-recommends \
    pulseaudio-utils \
    portaudio19-dev \
    python3-venv \
    python3-dev \
    python3-tk \
    libevdev-dev \
    xdotool \
    xclip

# ── 2. grupo input ─────────────────────────────────────────────────────────────
if ! id -nG "$USER" | grep -qw input; then
    echo "→ Adicionando $USER ao grupo 'input' …"
    sudo usermod -aG input "$USER"
    INPUT_GROUP_ADDED=1
else
    INPUT_GROUP_ADDED=0
fi

# ── 3. python venv ─────────────────────────────────────────────────────────────
echo "→ Criando venv em $VENV_DIR …"
mkdir -p "$VENV_DIR"
python3 -m venv --system-site-packages "$VENV_DIR"

# ── 4. dependências python ────────────────────────────────────────────────────
echo "→ Instalando pacotes Python …"
"$VENV_DIR/bin/pip" install --upgrade pip -q
"$VENV_DIR/bin/pip" install \
    faster-whisper \
    sounddevice \
    evdev \
    numpy \
    pydantic \
    pulsectl \
    huggingface-hub

echo "→ Instalando pyannote.audio (inclui PyTorch — pode demorar alguns minutos) …"
"$VENV_DIR/bin/pip" install pyannote.audio

echo "→ Instalando llama-cpp-python …"
"$VENV_DIR/bin/pip" install llama-cpp-python

# ── 5. modelo Whisper ─────────────────────────────────────────────────────────
WHISPER_MODEL="${MEETSAFE_MODEL:-base}"
echo "→ Pré-baixando modelo Whisper '$WHISPER_MODEL' …"
"$VENV_DIR/bin/python" -c "
import sys
from faster_whisper import WhisperModel
WhisperModel(sys.argv[1], device='cpu', compute_type='int8')
print('  Modelo Whisper em cache.')
" "$WHISPER_MODEL"

# ── 6. modelo LLM (GGUF) ─────────────────────────────────────────────────────
LLM_FILE="$MODELS_DIR/Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf"
if [[ -n "${MEETSAFE_LLM:-}" ]]; then
    echo "→ MEETSAFE_LLM definido manualmente — pulando download do modelo LLM."
elif [[ -f "$LLM_FILE" ]]; then
    echo "→ Modelo LLM já existe em $LLM_FILE — pulando download."
else
    echo "→ Baixando modelo LLM (~4.7 GB — pode demorar bastante) …"
    mkdir -p "$MODELS_DIR"
    "$VENV_DIR/bin/python" -c "
from huggingface_hub import hf_hub_download
import sys
hf_hub_download(
    repo_id='bartowski/Meta-Llama-3.1-8B-Instruct-GGUF',
    filename='Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf',
    local_dir=sys.argv[1],
)
print('  Modelo LLM baixado.')
" "$MODELS_DIR"
fi

# ── 7. launcher ───────────────────────────────────────────────────────────────
echo "→ Instalando launcher em $BIN_DIR/meetsafe …"
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/meetsafe" <<EOF
#!/usr/bin/env bash
exec "$VENV_DIR/bin/python" "$SCRIPT_DIR/meetsafe.py" "\$@"
EOF
chmod +x "$BIN_DIR/meetsafe"

# ── 8. serviço systemd ────────────────────────────────────────────────────────
echo "→ Instalando serviço systemd …"
mkdir -p "$SERVICE_DIR"
cat > "$SERVICE_DIR/meetsafe.service" <<EOF
[Unit]
Description=meetsafe — Meeting Transcription Daemon
After=graphical-session.target sound.target
PartOf=graphical-session.target

[Service]
Type=simple
ExecStart=$BIN_DIR/meetsafe
Restart=on-failure
RestartSec=5
Environment=DISPLAY=:0
Environment=PULSE_RUNTIME_PATH=/run/user/%U/pulse
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=graphical-session.target
EOF

systemctl --user daemon-reload
systemctl --user enable meetsafe.service

# ── pronto ────────────────────────────────────────────────────────────────────
echo
echo "╔══════════════════════════════════╗"
echo "║         Setup completo!          ║"
echo "╚══════════════════════════════════╝"
echo
echo "  ⚠  ANTES DE USAR:"
echo "     1. Crie uma conta em https://huggingface.co"
echo "     2. Aceite a licença em https://huggingface.co/pyannote/speaker-diarization-3.1"
echo "     3. Gere um token em https://huggingface.co/settings/tokens"
echo "     4. Configure o token no serviço:"
echo "        systemctl --user edit meetsafe"
echo "        Adicione:"
echo "        [Service]"
echo "        Environment=MEETSAFE_HF_TOKEN=hf_xxxx"
echo
echo "  Iniciar:   systemctl --user start meetsafe"
echo "  Status:    systemctl --user status meetsafe"
echo "  Logs:      journalctl --user -u meetsafe -f"
echo
echo "  Hotkey:    Alt+M para iniciar/parar gravação"
echo "  Saída:     ~/meetsafe/YYYY-MM-DD_HH-MM.md"
echo

if [[ "$INPUT_GROUP_ADDED" == "1" ]]; then
    echo "  ⚠  Você foi adicionado ao grupo 'input'."
    echo "     Faça logout e login antes de usar o meetsafe."
    echo
fi
