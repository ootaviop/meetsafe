#!/usr/bin/env python3
"""
meetsafe — Grave reuniões localmente com transcrição, diarização e sumarização.

Pressione Alt+M para iniciar; pressione de novo para parar.
As notas são salvas em ~/meetsafe/YYYY-MM-DD_HH-MM.md.

Env vars:
  MEETSAFE_MOD        modificadores da hotkey (default: KEY_LEFTALT,KEY_RIGHTALT)
  MEETSAFE_KEY        tecla principal (default: KEY_M)
  MEETSAFE_MODEL      modelo Whisper (default: base)
  MEETSAFE_LANG       idioma (default: pt)
  MEETSAFE_PROMPT     prompt inicial para o Whisper
  MEETSAFE_HF_TOKEN   token HuggingFace (necessário para diarização)
  MEETSAFE_LLM        path do modelo GGUF para sumarização
  MEETSAFE_CHUNK_MINS intervalo entre processamentos em minutos (default: 5)
  MEETSAFE_OUTPUT_DIR pasta de saída (default: ~/meetsafe)
  DISPLAY             display X11 (default: :0)
"""

import json
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
import evdev
from evdev import ecodes
from pydantic import BaseModel

# ── config ────────────────────────────────────────────────────────────────────
_MOD_NAMES     = os.getenv("MEETSAFE_MOD",    "KEY_LEFTALT,KEY_RIGHTALT").split(",")
_KEY_NAME      = os.getenv("MEETSAFE_KEY",    "KEY_M")
HOTKEY_MODS    = {getattr(ecodes, n.strip()) for n in _MOD_NAMES if hasattr(ecodes, n.strip())}
HOTKEY_MAIN    = getattr(ecodes, _KEY_NAME, ecodes.KEY_M)

if not HOTKEY_MODS:
    sys.exit(f"[meetsafe] ERRO: Modificador inválido: {os.getenv('MEETSAFE_MOD')!r}")

MODEL_SIZE     = os.getenv("MEETSAFE_MODEL",    "base")
LANGUAGE       = os.getenv("MEETSAFE_LANG",     "pt")
INITIAL_PROMPT = os.getenv("MEETSAFE_PROMPT",   "") or None
HF_TOKEN       = os.getenv("MEETSAFE_HF_TOKEN", "")
CHUNK_SECS     = float(os.getenv("MEETSAFE_CHUNK_MINS", "5")) * 60
OUTPUT_DIR     = Path(os.getenv("MEETSAFE_OUTPUT_DIR",
                                str(Path.home() / "meetsafe"))).expanduser()
_LLM_DEFAULT   = str(Path.home() / ".local/share/meetsafe/models"
                     / "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf")
LLM_PATH       = os.getenv("MEETSAFE_LLM", _LLM_DEFAULT)

SAMPLE_RATE    = 16_000
BLOCKSIZE      = 512

_DISPLAY_ENV    = os.getenv("DISPLAY", ":0")
_DBUS_ENV       = os.getenv("DBUS_SESSION_BUS_ADDRESS", "")
_SUBPROCESS_ENV = {**os.environ, "DISPLAY": _DISPLAY_ENV,
                   "DBUS_SESSION_BUS_ADDRESS": _DBUS_ENV}


# ── data models ───────────────────────────────────────────────────────────────
class ActionItem(BaseModel):
    tarefa: str
    responsavel: str | None = None
    prazo: str | None = None


class MeetingNotes(BaseModel):
    topicos: list[str] = []
    decisoes: list[str] = []
    action_items: list[ActionItem] = []
    resumo: str = ""


# ── shared state ──────────────────────────────────────────────────────────────
_state      = "IDLE"   # "IDLE" | "RECORDING" | "FINALIZING"
_state_lock = threading.Lock()

_mic_buf: list[np.ndarray] = []
_mon_buf: list[np.ndarray] = []
_mic_lock  = threading.Lock()
_mon_lock  = threading.Lock()

_parec_proc:   subprocess.Popen | None  = None
_chunk_timer:  threading.Timer | None   = None
_chunk_thread: threading.Thread | None  = None

_meeting_dt:    datetime | None = None  # wall-clock start
_meeting_t0:    float = 0.0             # monotonic start
_chunk_offset:  float = 0.0             # seconds from meeting start to current chunk

_notes             = MeetingNotes()
_transcript_lines: list[str] = []

_indicator_q: queue.SimpleQueue = queue.SimpleQueue()


# ── recording indicator ───────────────────────────────────────────────────────
def _run_indicator() -> None:
    try:
        import tkinter as tk
        root = tk.Tk()
    except Exception:
        return

    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.attributes("-alpha", 0.88)
    sw = root.winfo_screenwidth()
    root.geometry(f"110x28+{sw - 120}+8")

    lbl = tk.Label(root, text="  ● REC  ",
                   bg="#cc2020", fg="white",
                   font=("sans-serif", 10, "bold"))
    lbl.pack(fill="both", expand=True)
    root.withdraw()

    def _poll() -> None:
        try:
            while True:
                val = _indicator_q.get_nowait()
                if val is False:
                    root.withdraw()
                elif val == "proc":
                    lbl.config(text="  ⏳ ...  ", bg="#cc7700")
                    root.deiconify()
                    root.lift()
                else:
                    lbl.config(text="  ● REC  ", bg="#cc2020")
                    root.deiconify()
                    root.lift()
        except queue.Empty:
            pass
        root.after(80, _poll)

    root.after(80, _poll)
    root.mainloop()


# ── notifications & feedback ──────────────────────────────────────────────────
def _notify(title: str, body: str = "", timeout_ms: int = 4000) -> None:
    subprocess.Popen(
        ["notify-send", "--app-name=meetsafe", "-t", str(timeout_ms), title, body],
        env=_SUBPROCESS_ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )


def _beep(freq: float, dur: float = 0.12) -> None:
    try:
        t    = np.linspace(0, dur, int(SAMPLE_RATE * dur), endpoint=False)
        env  = np.ones_like(t)
        fade = int(SAMPLE_RATE * 0.01)
        env[:fade]  = np.linspace(0, 1, fade)
        env[-fade:] = np.linspace(1, 0, fade)
        wave = (0.5 * env * np.sin(2 * np.pi * freq * t)).astype(np.float32)
        sd.play(wave, SAMPLE_RATE, blocking=False)
    except Exception:
        pass


# ── audio capture ─────────────────────────────────────────────────────────────
def _mic_callback(indata, _frames, _time_info, _status) -> None:
    if _state == "RECORDING":
        with _mic_lock:
            _mic_buf.append(indata[:, 0].copy())


def _find_monitor_source() -> str:
    try:
        import pulsectl
        with pulsectl.Pulse("meetsafe") as pulse:
            return pulse.server_info().default_sink_name + ".monitor"
    except Exception:
        return "auto_null.monitor"


def _read_monitor(proc: subprocess.Popen) -> None:
    chunk_bytes = BLOCKSIZE * 4  # float32le = 4 bytes per sample
    while proc.poll() is None:
        data = proc.stdout.read(chunk_bytes)
        if not data or len(data) < chunk_bytes:
            break
        arr = np.frombuffer(data, dtype=np.float32).copy()
        if _state == "RECORDING":
            with _mon_lock:
                _mon_buf.append(arr)


# ── audio mix ─────────────────────────────────────────────────────────────────
def _mix(mic_frames: list[np.ndarray], mon_frames: list[np.ndarray]) -> np.ndarray:
    def _cat_norm(frames: list[np.ndarray]) -> np.ndarray | None:
        if not frames:
            return None
        arr  = np.concatenate(frames)
        peak = np.max(np.abs(arr))
        return arr / peak if peak > 1e-6 else arr

    mic = _cat_norm(mic_frames)
    mon = _cat_norm(mon_frames)

    if mic is None and mon is None:
        return np.zeros(0, dtype=np.float32)
    if mic is None:
        return mon
    if mon is None:
        return mic

    n = min(len(mic), len(mon))
    return (mic[:n] + mon[:n]) * 0.5


# ── diarization ───────────────────────────────────────────────────────────────
def _load_diarizer():
    if not HF_TOKEN:
        print("[meetsafe] MEETSAFE_HF_TOKEN não definido — diarização desativada.", flush=True)
        return None
    try:
        from pyannote.audio import Pipeline
        import torch
        pipe = Pipeline.from_pretrained(
            "pyannote/speaker-diarization-3.1",
            use_auth_token=HF_TOKEN,
        )
        device = "cuda" if torch.cuda.is_available() else "cpu"
        pipe.to(torch.device(device))
        print(f"[meetsafe] Diarizador carregado em {device}.", flush=True)
        return pipe
    except Exception as exc:
        print(f"[meetsafe] Diarização indisponível: {exc}", flush=True)
        return None


def _dominant_speaker(diarization, start: float, end: float) -> str:
    overlap: dict[str, float] = {}
    for turn, _, speaker in diarization.itertracks(yield_label=True):
        o = min(turn.end, end) - max(turn.start, start)
        if o > 0:
            overlap[speaker] = overlap.get(speaker, 0.0) + o
    return max(overlap, key=overlap.get) if overlap else "Speaker"


def _diarize(diarizer, audio: np.ndarray):
    if diarizer is None or len(audio) < SAMPLE_RATE:
        return None
    try:
        import torch
        waveform = torch.tensor(audio).unsqueeze(0)
        return diarizer({"waveform": waveform, "sample_rate": SAMPLE_RATE})
    except Exception as exc:
        print(f"[meetsafe] Erro na diarização: {exc}", flush=True)
        return None


# ── LLM summarization ─────────────────────────────────────────────────────────
def _load_llm():
    if not Path(LLM_PATH).exists():
        print(f"[meetsafe] Modelo LLM não encontrado em {LLM_PATH} — sumarização desativada.",
              flush=True)
        return None
    try:
        from llama_cpp import Llama
        llm = Llama(model_path=LLM_PATH, n_ctx=8192, n_gpu_layers=-1, verbose=False)
        print("[meetsafe] LLM carregado.", flush=True)
        return llm
    except Exception as exc:
        print(f"[meetsafe] LLM indisponível: {exc}", flush=True)
        return None


def _update_notes(llm, current: MeetingNotes,
                  new_transcript: str, chunk_mins: float) -> MeetingNotes:
    if llm is None or not new_transcript.strip():
        return current
    try:
        prompt = (
            "Você é um assistente de reuniões. Atualize as notas abaixo com o novo trecho "
            "da transcrição. Preserve informações anteriores e adicione apenas o que for novo.\n\n"
            f"Notas atuais:\n{current.model_dump_json(indent=2)}\n\n"
            f"Novo trecho ({chunk_mins:.0f} min):\n{new_transcript}\n\n"
            "Retorne as notas atualizadas como JSON."
        )
        result = llm.create_chat_completion(
            messages=[{"role": "user", "content": prompt}],
            response_format={
                "type": "json_object",
                "schema": MeetingNotes.model_json_schema(),
            },
            temperature=0.1,
        )
        raw = result["choices"][0]["message"]["content"]
        return MeetingNotes.model_validate_json(raw)
    except Exception as exc:
        print(f"[meetsafe] Erro na sumarização: {exc}", flush=True)
        return current


# ── chunk pipeline ─────────────────────────────────────────────────────────────
def _process_chunk(whisper: WhisperModel, diarizer, llm,
                   mic_frames: list[np.ndarray], mon_frames: list[np.ndarray],
                   offset_secs: float) -> None:
    global _notes, _transcript_lines

    audio = _mix(mic_frames, mon_frames)
    if len(audio) < SAMPLE_RATE // 2:
        return

    if np.max(np.abs(audio)) < 5e-4:
        return

    lang = None if LANGUAGE == "auto" else LANGUAGE

    try:
        segments_gen, _ = whisper.transcribe(
            audio,
            language           = lang,
            beam_size          = 5,
            vad_filter         = True,
            without_timestamps = False,
            initial_prompt     = INITIAL_PROMPT,
        )
        segments = list(segments_gen)
    except Exception as exc:
        print(f"[meetsafe] Erro na transcrição: {exc}", flush=True)
        return

    if not segments:
        return

    diarization = _diarize(diarizer, audio)

    chunk_lines: list[str] = []
    for seg in segments:
        abs_start = offset_secs + seg.start
        speaker   = _dominant_speaker(diarization, seg.start, seg.end) if diarization else "Speaker"
        ts        = _format_ts(abs_start)
        line      = f"[{ts}] **{speaker}**: {seg.text.strip()}"
        chunk_lines.append(line)

    chunk_text = "\n".join(chunk_lines)
    print(f"[meetsafe] Chunk processado ({len(chunk_lines)} segmentos).", flush=True)

    _transcript_lines.extend(chunk_lines)
    _notes = _update_notes(llm, _notes, chunk_text, CHUNK_SECS / 60)

    _indicator_q.put(True)  # volta ao REC após processamento


def _format_ts(secs: float) -> str:
    h = int(secs // 3600)
    m = int((secs % 3600) // 60)
    s = int(secs % 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


# ── output ────────────────────────────────────────────────────────────────────
def _save_output() -> Path:
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    fname = (_meeting_dt or datetime.now()).strftime("%Y-%m-%d_%H-%M") + ".md"
    out   = OUTPUT_DIR / fname

    lines: list[str] = []
    dt_str = (_meeting_dt or datetime.now()).strftime("%d/%m/%Y %H:%M")
    lines.append(f"# Reunião — {dt_str}\n")

    if _notes.topicos:
        lines.append("## Tópicos discutidos")
        lines.extend(f"- {t}" for t in _notes.topicos)
        lines.append("")

    if _notes.decisoes:
        lines.append("## Decisões")
        lines.extend(f"- {d}" for d in _notes.decisoes)
        lines.append("")

    if _notes.action_items:
        lines.append("## Action items")
        lines.append("| Tarefa | Responsável | Prazo |")
        lines.append("|--------|-------------|-------|")
        for ai in _notes.action_items:
            lines.append(f"| {ai.tarefa} | {ai.responsavel or '—'} | {ai.prazo or '—'} |")
        lines.append("")

    if _notes.resumo:
        lines.append("## Resumo executivo")
        lines.append(_notes.resumo)
        lines.append("")

    if _transcript_lines:
        lines.append("## Transcrição completa")
        lines.extend(_transcript_lines)

    out.write_text("\n".join(lines), encoding="utf-8")
    return out


# ── recording control ─────────────────────────────────────────────────────────
def _on_chunk_timer(whisper: WhisperModel, diarizer, llm) -> None:
    global _chunk_thread, _chunk_offset

    with _mic_lock:
        mic_frames = list(_mic_buf)
        _mic_buf.clear()
    with _mon_lock:
        mon_frames = list(_mon_buf)
        _mon_buf.clear()

    offset          = _chunk_offset
    _chunk_offset  += CHUNK_SECS

    _indicator_q.put("proc")

    _chunk_thread = threading.Thread(
        target=_process_chunk,
        args=(whisper, diarizer, llm, mic_frames, mon_frames, offset),
        daemon=True,
    )
    _chunk_thread.start()

    with _state_lock:
        if _state == "RECORDING":
            _schedule_chunk(whisper, diarizer, llm)


def _schedule_chunk(whisper: WhisperModel, diarizer, llm) -> None:
    global _chunk_timer
    _chunk_timer = threading.Timer(CHUNK_SECS, _on_chunk_timer, args=(whisper, diarizer, llm))
    _chunk_timer.daemon = True
    _chunk_timer.start()


def _start_recording(monitor_source: str, whisper: WhisperModel, diarizer, llm) -> None:
    global _parec_proc, _meeting_dt, _meeting_t0, _chunk_offset, _notes, _transcript_lines

    _meeting_dt        = datetime.now()
    _meeting_t0        = time.monotonic()
    _chunk_offset      = 0.0
    _notes             = MeetingNotes()
    _transcript_lines  = []

    with _mic_lock:
        _mic_buf.clear()
    with _mon_lock:
        _mon_buf.clear()

    _parec_proc = subprocess.Popen(
        ["parec", f"--device={monitor_source}",
         "--format=float32le", f"--rate={SAMPLE_RATE}", "--channels=1"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    threading.Thread(target=_read_monitor, args=(_parec_proc,), daemon=True).start()

    _schedule_chunk(whisper, diarizer, llm)


def _stop_recording(whisper: WhisperModel, diarizer, llm) -> None:
    global _parec_proc

    if _chunk_timer:
        _chunk_timer.cancel()

    if _parec_proc:
        _parec_proc.terminate()
        _parec_proc = None

    with _mic_lock:
        mic_frames = list(_mic_buf)
        _mic_buf.clear()
    with _mon_lock:
        mon_frames = list(_mon_buf)
        _mon_buf.clear()

    offset = _chunk_offset

    def _finalize() -> None:
        global _state

        if _chunk_thread and _chunk_thread.is_alive():
            _chunk_thread.join()

        _indicator_q.put("proc")
        _process_chunk(whisper, diarizer, llm, mic_frames, mon_frames, offset)

        try:
            out = _save_output()
            print(f"[meetsafe] Notas salvas em {out}", flush=True)
            _notify("meetsafe ✓", f"Notas salvas em {out.name}", timeout_ms=8000)
        except Exception as exc:
            print(f"[meetsafe] Erro ao salvar: {exc}", flush=True)
            _notify("meetsafe ✗", f"Erro ao salvar: {exc}"[:120], timeout_ms=6000)

        _indicator_q.put(False)
        with _state_lock:
            _state = "IDLE"

    threading.Thread(target=_finalize, daemon=True).start()


# ── keyboard ──────────────────────────────────────────────────────────────────
def _pick_keyboards() -> list[evdev.InputDevice]:
    seen_phys: set[str] = set()
    result: list[evdev.InputDevice] = []
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
            try:
                caps = dev.capabilities()
                keys = caps.get(ecodes.EV_KEY, [])
                if not (ecodes.KEY_A in keys and ecodes.KEY_SPACE in keys):
                    dev.close()
                    continue
                phys = dev.phys or path
                if phys in seen_phys:
                    dev.close()
                    continue
                seen_phys.add(phys)
                result.append(dev)
            except Exception:
                dev.close()
        except (PermissionError, OSError):
            pass
    return result


def _listen(dev: evdev.InputDevice, monitor_source: str,
            whisper: WhisperModel, diarizer, llm) -> None:
    global _state
    held_mods: set[int] = set()

    try:
        for evt in dev.read_loop():
            if evt.type != ecodes.EV_KEY:
                continue

            if evt.code in HOTKEY_MODS:
                if evt.value == 1:
                    held_mods.add(evt.code)
                elif evt.value == 0:
                    held_mods.discard(evt.code)
                continue

            if evt.code != HOTKEY_MAIN or evt.value != 1 or not (held_mods & HOTKEY_MODS):
                continue

            with _state_lock:
                if _state == "IDLE":
                    _state = "RECORDING"
                    _beep(880)
                    _indicator_q.put(True)
                    _notify("🎙 meetsafe — Gravando…",
                            "Pressione Alt+M para parar e salvar.", timeout_ms=8000)
                    print("[meetsafe] ● gravando …", flush=True)
                    _start_recording(monitor_source, whisper, diarizer, llm)

                elif _state == "RECORDING":
                    _state = "FINALIZING"
                    _beep(440)
                    _notify("meetsafe", "Finalizando e salvando…", timeout_ms=5000)
                    print("[meetsafe] ■ finalizando …", flush=True)
                    _stop_recording(whisper, diarizer, llm)

    except OSError:
        print(f"[meetsafe] Teclado desconectado: {dev.path}", flush=True)
        _notify("meetsafe", f"Teclado desconectado: {dev.path}", timeout_ms=4000)


# ── device selection ──────────────────────────────────────────────────────────
def _pick_device() -> tuple[str, str]:
    try:
        import ctranslate2
        if "float16" in ctranslate2.get_supported_compute_types("cuda"):
            _silent = np.zeros(SAMPLE_RATE, dtype=np.float32)
            # will raise if CUDA libs are missing at runtime
            test_model = WhisperModel(MODEL_SIZE, device="cuda", compute_type="float16")
            list(test_model.transcribe(_silent, language="pt")[0])
            return "cuda", "float16"
    except Exception:
        pass
    return "cpu", "int8"


# ── entry point ───────────────────────────────────────────────────────────────
def main() -> None:
    device, compute_type = _pick_device()
    if device != "cpu":
        print(f"[meetsafe] CUDA disponível — usando {device}/{compute_type}.", flush=True)

    whisper = WhisperModel(
        MODEL_SIZE,
        device       = device,
        compute_type = compute_type,
        num_workers  = 2,
        cpu_threads  = min(4, os.cpu_count() or 4),
    )

    diarizer = _load_diarizer()
    llm      = _load_llm()

    monitor_source = _find_monitor_source()
    print(f"[meetsafe] Monitor source: {monitor_source}", flush=True)

    keyboards = _pick_keyboards()
    if not keyboards:
        sys.exit(
            "[meetsafe] ERRO: Nenhum teclado encontrado.\n"
            "  Execute: sudo usermod -aG input $USER\n"
            "  Depois faça logout e login novamente."
        )

    stream = sd.InputStream(
        samplerate = SAMPLE_RATE,
        channels   = 1,
        dtype      = np.float32,
        callback   = _mic_callback,
        blocksize  = BLOCKSIZE,
    )

    def _shutdown(_sig, _frame) -> None:
        print("\n[meetsafe] Encerrando.", flush=True)
        if _parec_proc:
            _parec_proc.terminate()
        stream.stop()
        sys.exit(0)

    signal.signal(signal.SIGINT,  _shutdown)
    signal.signal(signal.SIGTERM, _shutdown)

    threading.Thread(target=_run_indicator, daemon=True).start()

    print("[meetsafe] Pronto. Pressione Alt+M para iniciar/parar a gravação.", flush=True)

    with stream:
        for kb in keyboards[:-1]:
            threading.Thread(
                target=_listen,
                args=(kb, monitor_source, whisper, diarizer, llm),
                daemon=True,
            ).start()
        _listen(keyboards[-1], monitor_source, whisper, diarizer, llm)

    sys.exit(1)


if __name__ == "__main__":
    main()
