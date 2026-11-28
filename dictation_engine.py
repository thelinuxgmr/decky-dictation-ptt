#!/usr/bin/env python3
"""
Decky Dictation PTT recognition engine (Whisper build).

Runs as the desktop session user, under the plugin's private venv (the
backend installs faster-whisper there on first run). While it runs it
records microphone audio; when the backend stops it (push-to-talk release
or the QAM toggle), it transcribes the whole utterance at once with
faster-whisper (OpenAI's Whisper "small.en" model, CTranslate2 int8 on
CPU) and types the result into the focused window with ydotool.

Two kinds of utterance:

- Normal speech: typed as-is. Whisper gives real punctuation and
  capitalization, a large vocabulary, and transcribes profanity as
  spoken.
- WoW slash commands: an utterance starting with "slash" or "command"
  becomes a slash command ("slash dance" -> "/dance", "slash guild
  hello" -> "/g hello"); the command is typed and Enter is pressed.

Near-silence produces nothing at all: an RMS gate plus Whisper's
no-speech threshold keep the model from hallucinating text onto quiet
audio.

Recorders tried in order:
  1. parec     raw s16le 16 kHz mono   (PulseAudio / pipewire-pulse)
  2. pw-record WAV stream on stdout    (PipeWire, stock SteamOS)
  3. ffmpeg    -f pulse -> raw s16le   (fallback)

Usage:
  dictation_engine.py --model-dir DIR --ydotool PATH --socket PATH \
      [--model-name NAME] [--selftest-seconds N] [--no-type]

Audio is processed in memory and never recorded to disk or transmitted.
"""

import argparse
import os
import re
import select
import shutil
import signal
import struct
import subprocess
import sys
import time

import numpy as np
from faster_whisper import WhisperModel

SAMPLE_RATE = 16000
CHUNK = 8192  # bytes = 4096 samples = 0.256 s at 16 kHz s16le mono

# ---------------------------------------------------------------------------
# Vocabulary biasing. Whisper's initial_prompt primes it with words and
# phrasings to expect. Put YOUR words in CUSTOM_WORDS: character names,
# guild mates, game titles, your town, anything you say often that a
# general model might mangle. The WoW command examples after it are what
# make slash-command words win ties in command mode.
# ---------------------------------------------------------------------------
CUSTOM_WORDS = ""

WOW_PROMPT = (
    "Command slash dance. Slash reload. Slash invite. Slash sit. "
    "Slash silly. Slash wave. Slash bow. Slash cheer. Slash laugh. "
    "Slash kneel. Slash salute. Slash train. Slash sleep. Slash stand. "
    "Slash guild. Slash say. Slash party. Slash raid. Slash whisper."
)

PROMPT = " ".join(p for p in (CUSTOM_WORDS, WOW_PROMPT) if p)

# Spoken first word -> actual WoW command name, applied in command position only.
ALIASES = {
    "gee": "g", "ess": "s", "pee": "p",
    "guild": "g", "say": "s", "party": "p", "whisper": "w",
    "congratulations": "congrats", "clap": "applause", "dam": "dance",
}

KNOWN_COMMANDS = {
    "dance", "sit", "silly", "wave", "bow", "cheer", "laugh", "cry",
    "kneel", "salute", "train", "sleep", "stand", "reload", "invite",
    "guild", "say", "party", "raid", "whisper", "follow", "assist",
    "thank", "sorry", "welcome", "congrats", "applause", "point", "nod",
    "shake", "flex", "chicken", "roar", "kiss", "hug", "g", "s", "p", "w",
}


def as_command(text: str):
    """Return the slash-command string if this utterance is a command, else None."""
    words = re.findall(r"[A-Za-z']+", text)
    if not words:
        return None
    lowered = [w.lower() for w in words]
    rest = None
    first = lowered[0]
    if first == "command":
        rest = words[1:]
        if rest and rest[0].lower() in ("slash", "sash", "flash"):
            rest = rest[1:]
    elif first == "slash" and len(words) >= 2:
        rest = words[1:]
    elif first.startswith("slash") and len(first) > 5:
        # "slashdance" said as one slurred word
        rest = [words[0][5:]] + words[1:]
    elif first in ("sash", "flash") and len(words) >= 2 and lowered[1] in KNOWN_COMMANDS:
        # likely mis-hear of "slash", but only trust it before a known command
        rest = words[1:]
    if not rest:
        return None
    name = rest[0].lower()
    name = ALIASES.get(name, name)
    # Fuzzy rescue: a mis-heard name that is a unique prefix of a known
    # command ("dan" for "dance") almost certainly means that command.
    if name not in KNOWN_COMMANDS and len(name) >= 3:
        cands = [k for k in KNOWN_COMMANDS if k.startswith(name)]
        if len(cands) == 1:
            name = cands[0]
    args = rest[1:]
    # One press = one command: if a new command word shows up in the args
    # (he repeated himself, or Whisper echoed), cut the args there.
    cut = []
    for w in args:
        if w.lower() in ("slash", "command", "sash", "flash"):
            break
        cut.append(w)
    cmd = "/" + name
    if cut:
        cmd += " " + " ".join(cut)
    return cmd


class WavStream:
    """Strips a RIFF/WAV header incrementally; passes PCM through after it.

    If the stream does not start with RIFF/WAVE it is treated as raw PCM.
    """

    def __init__(self):
        self.buf = bytearray()
        self.started = False

    def feed(self, chunk: bytes) -> bytes:
        if self.started:
            return chunk
        self.buf += chunk
        if len(self.buf) < 12:
            return b""
        if self.buf[0:4] != b"RIFF" or self.buf[8:12] != b"WAVE":
            self.started = True
            out = bytes(self.buf)
            self.buf.clear()
            return out
        pos = 12
        while pos + 8 <= len(self.buf):
            cid = bytes(self.buf[pos : pos + 4])
            size = struct.unpack("<I", self.buf[pos + 4 : pos + 8])[0]
            if cid == b"data":
                out = bytes(self.buf[pos + 8 :])
                self.buf.clear()
                self.started = True
                return out
            if len(self.buf) < pos + 8 + size:
                return b""  # wait for the rest of this chunk
            pos += 8 + size + (size & 1)
        return b""


def recorder_candidates():
    cands = []
    if shutil.which("parec"):
        cands.append(
            (
                "parec",
                [
                    "parec",
                    "--format=s16le",
                    f"--rate={SAMPLE_RATE}",
                    "--channels=1",
                    "--raw",
                ],
                False,
            )
        )
    if shutil.which("pw-record"):
        cands.append(
            (
                "pw-record",
                [
                    "pw-record",
                    "--format=s16le",
                    f"--rate={SAMPLE_RATE}",
                    "--channels=1",
                    "-",
                ],
                True,
            )
        )
    if shutil.which("ffmpeg"):
        cands.append(
            (
                "ffmpeg",
                [
                    "ffmpeg",
                    "-loglevel",
                    "error",
                    "-f",
                    "pulse",
                    "-i",
                    "default",
                    "-ar",
                    str(SAMPLE_RATE),
                    "-ac",
                    "1",
                    "-f",
                    "s16le",
                    "-",
                ],
                False,
            )
        )
    return cands


def start_recorder(log):
    """Returns (Popen, WavStream|None, first_chunk) for the first recorder
    that produces audio within 3 seconds."""
    for name, cmd, is_wav in recorder_candidates():
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL
            )
        except Exception as exc:
            log(f"recorder {name}: spawn failed: {exc}")
            continue
        fd = proc.stdout.fileno()
        ready, _, _ = select.select([fd], [], [], 3.0)
        if ready:
            first = os.read(fd, CHUNK)
            if first:
                log(f"recorder: using {name}")
                return proc, (WavStream() if is_wav else None), first
        if proc.poll() is None:
            # Alive but silent so far; accept it (quiet room).
            log(f"recorder: using {name} (no audio yet)")
            return proc, (WavStream() if is_wav else None), b""
        log(f"recorder {name}: exited immediately (rc={proc.returncode})")
    return None, None, b""


_stop = False


def _handle_signal(signum, frame):
    global _stop
    _stop = True


def transcribe(model, pcm: bytes, log) -> str:
    """Run Whisper over the recorded PCM; return the transcript or ''."""
    raw = np.frombuffer(pcm, dtype=np.int16)
    if raw.size < SAMPLE_RATE // 2:  # shorter than half a second
        return ""
    audio = raw.astype(np.float32) / 32768.0
    rms = float(np.sqrt(np.mean(audio ** 2))) if audio.size else 0.0
    if rms < 0.004:  # silence gate: never let Whisper hallucinate on quiet audio
        log("silence gate: nothing typed")
        return ""
    # Pad both ends with silence: short clips (slash commands) decode far
    # more reliably, and a first syllable clipped by recorder startup survives.
    pad = np.zeros(5600, dtype=np.float32)  # 0.35s at 16kHz
    audio = np.concatenate([pad, audio, pad])
    short = raw.size < 40000  # under ~2.5s: skip VAD, it eats tiny clips
    segments, _info = model.transcribe(
        audio,
        beam_size=1,
        language="en",
        initial_prompt=PROMPT,
        vad_filter=not short,
        no_speech_threshold=0.6,
        condition_on_previous_text=False,
        repetition_penalty=1.1,
        temperature=0.0,
        max_new_tokens=160,
    )
    return "".join(seg.text for seg in segments).strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model-dir", required=True,
                    help="directory holding (or receiving) the Whisper model files")
    ap.add_argument("--model-name", default="small.en")
    ap.add_argument("--ydotool", required=True)
    ap.add_argument("--socket", required=True)
    ap.add_argument("--selftest-seconds", type=float, default=0)
    ap.add_argument("--no-type", action="store_true")
    args = ap.parse_args()

    def log(msg):
        print(f"[engine] {msg}", flush=True)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    # Load the model first: it warms up while the user is still speaking,
    # so transcription starts the moment they let go of the paddles.
    try:
        model = WhisperModel(
            args.model_name,
            device="cpu",
            compute_type="int8",
            cpu_threads=min(8, os.cpu_count() or 4),
            download_root=args.model_dir,
        )
    except Exception as exc:
        log(f"model load failed: {exc}")
        return 4
    log(f"model loaded ({args.model_name})")

    proc, wav, pending = start_recorder(log)
    if proc is None:
        log("no working audio recorder found")
        return 3
    env = dict(os.environ)
    env["YDOTOOL_SOCKET"] = args.socket

    def type_text(text: str):
        if args.no_type or not text:
            return
        try:
            subprocess.run(
                [args.ydotool, "type", "--", text],
                env=env,
                timeout=30,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            log(f"ydotool type failed: {exc}")

    def type_command(cmd: str):
        # Type the command, then press Enter so the game executes it.
        type_text(cmd)
        if args.no_type:
            return
        try:
            subprocess.run(
                [args.ydotool, "key", "28:1", "28:0"],
                env=env,
                timeout=10,
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception as exc:
            log(f"ydotool key failed: {exc}")

    pcm = bytearray()
    deadline = time.time() + args.selftest_seconds if args.selftest_seconds else None
    fd = proc.stdout.fileno()
    try:
        while not _stop:
            if pending:
                chunk, pending = pending, b""
            else:
                if proc.poll() is not None:
                    break
                ready, _, _ = select.select([fd], [], [], 0.2)
                if not ready:
                    if deadline and time.time() > deadline:
                        break
                    continue
                chunk = os.read(fd, CHUNK)
                if not chunk:
                    break
            if wav is not None:
                chunk = wav.feed(chunk)
                if not chunk:
                    continue
            pcm += chunk
            if deadline and time.time() > deadline:
                break
    finally:
        try:
            proc.terminate()
        except Exception:
            pass

    if pcm:
        try:
            text = transcribe(model, bytes(pcm), log)
        except Exception as exc:
            log(f"transcription failed: {exc}")
            text = ""
        if text:
            cmd = as_command(text)
            if cmd is not None:
                log(f"heard={text!r} -> CMD {cmd}")
                type_command(cmd)
            else:
                log(f"heard={text!r} -> prose")
                type_text(text)
    log("engine exiting cleanly")
    return 0


if __name__ == "__main__":
    sys.exit(main())
