# Decky Dictation PTT

**Offline voice dictation for Steam Deck Game Mode — now powered by OpenAI's Whisper, with push-to-talk on the back paddles.**

By **LinuxGmr and Asuka**.

It's voice-to-text for any active text box: click into the box, hold the two
paddles together for two seconds, start speaking, and your voice is turned
into text and typed in for you. Perfect for games like World of Warcraft, or
any chat room, where you'd rather keep playing than stop and use a keyboard.
It works in whatever app has focus: game chat, store search, browser fields,
anything. Recognition runs 100% on-device with the Whisper speech model —
no account, no cloud, no audio ever leaves your Deck.

*Not to be confused with the older, unmaintained "Decky Dictation" plugin:
this is a separate plugin, written independently. It works in any focused
field (including the home UI, store search, and Steam chat, where the older
one does not), adds push-to-talk on the back paddles, and has a built-in
WoW slash-command mode (see below).*

## New in 2.0 — the Whisper upgrade

Version 1.x used the Vosk recognizer with its small 40 MB model. It worked,
but it typed like a telegram: no punctuation, no capitals, a small
vocabulary that stumbled over names and game terms. **2.0 replaces Vosk
with OpenAI's Whisper** (the `small.en` model, running locally through
faster-whisper / CTranslate2 in int8 on the CPU). The difference is not
subtle:

- **Real sentences.** Whisper writes with punctuation, capitalization,
  and formatting — what gets typed reads like you typed it yourself,
  not like a ransom note.
- **A vastly bigger vocabulary.** Names, places, slang, game terms,
  character names — the things the old model garbled are just handled.
- **It writes what you actually said.** Profanity included, exactly as
  spoken — no censoring, no weird substitutions.
- **Teach it your words.** One line at the top of the engine
  (`CUSTOM_WORDS` in `dictation_engine.py`) primes Whisper with your
  character names, guild mates, games, anything you say often.
- **No hallucinated text.** Whisper's one famous bad habit is inventing
  phrases ("thanks for watching!") on silent audio. A silence gate plus
  Whisper's no-speech threshold mean quiet audio types *nothing*.
- **Tuned for the Deck's CPU.** Greedy decoding, a token cap, silence
  padding for short clips, and the model warms up while you're still
  holding the paddles and speaking — a slash command comes back in
  about 3 seconds, a full sentence in roughly 6–8.

One honest trade-off: v1 typed word-by-word *while* you spoke; v2 types
the whole utterance the moment you let go of the paddles. In practice it
feels faster, and the text is dramatically better.

Everything else about the privacy story is unchanged: after the one-time
setup download, recognition is fully offline and on-device.

## Made for WoW players: slash-command mode

Start an utterance with **"slash"** (or **"command"**) and dictation
sends a real slash command instead of prose — it types the command and
presses Enter for you:

- **Emotes:** "slash dance" → `/dance`. Also wave, bow, cheer, laugh,
  cry, kneel, salute, train, sleep, sit, silly, stand, flex, roar,
  chicken, hug, kiss, point, nod, thank, sorry, welcome, congrats,
  and more.
- **Chat channels:** "slash guild anyone up for a run?" →
  `/g anyone up for a run?`. Say, party, raid, and whisper work the
  same way — or just spell the letter: "slash gee …" → `/g …`.
- **Utility:** "slash reload" → `/reload`, "slash invite Name" →
  `/invite Name`, "slash follow" → `/follow`.
- **It's forgiving.** Mis-hears ("sash", "flash"), a slurred
  "slashdance", and near-misses ("slash dan" → `/dance`) all land on
  the right command, because the recognizer is primed with WoW command
  words and command names get a fuzzy-match rescue. One press is one
  command — if you repeat yourself mid-utterance, the extra is trimmed.

This grew out of playing WoW on the Deck with a controller: chatting,
emoting, and running guild chat without ever putting the pad down.

## How to use it

**Push-to-talk (the best way):** click into the text box you want to type in,
then **hold both back paddles — L4 and R4 — together, wait at least two seconds,
and then start speaking.** Waiting that beat before you talk is what makes it
capture everything. Keep holding while you speak; let go of the paddles to
stop, and your words are typed out.

**Toggle mode:** open the Quick Access Menu → Decky → Decky Dictation PTT and flip
the Dictation switch on, speak, then flip it off when you're done.

### A note about the back paddles

Push-to-talk uses **both** back paddles as its button, so think about what
your games bind to L4 and R4:

- If a game has actions bound to the paddles, holding both to dictate can
  trigger those actions too. Consider leaving the paddles unbound in games
  where you chat a lot, or binding just one of them — dictation only listens
  for the two held *together*.
- If your paddles are spoken for, just use **toggle mode** instead: the QAM
  switch starts and stops dictation and leaves both paddles completely free
  for your game.
- The regular on-screen keyboard is unaffected either way — Steam + X still
  brings it up whenever you'd rather type by hand.

## First run

The first time you start dictation, the plugin builds a private Python
environment in its own data folder, installs the faster-whisper runtime
from PyPI, and downloads the Whisper `small.en` speech model (~460 MB)
from the Hugging Face hub. It needs internet and a few minutes — once.
After that one setup, dictation works completely offline.

## How it works

- The Decky backend (Python, running as root) watches the controller's
  hidraw reports for the L4+R4 chord (byte 13, bits 1+2) with press/release
  debounce, and starts/stops the recognizer accordingly.
- The recognizer runs as your session user, records the microphone
  (`parec`, `pw-record`, or `ffmpeg`, whichever your system has) while
  dictation is active, then transcribes the utterance with faster-whisper
  and types the result with the bundled `ydotoold`/`ydotool` over
  `/dev/uinput`. Slash commands are typed and confirmed with Enter.
- Audio is processed in memory and never recorded or transmitted anywhere.

## Plugin backend checklist (for store review)

- Custom backend other than Python: **No** — the backend and recognizer
  are Python 3.
- Third-party Python packages: **Yes** — the recognizer uses
  faster-whisper, CTranslate2, and NumPy, installed at first run from
  PyPI (faster-whisper pinned to 1.2.1) into a private venv inside the
  plugin's own runtime folder. Nothing is installed system-wide.
- Third-party FOSS tool without statically linked dependencies: **Yes** —
  `ydotool`/`ydotoold` (AGPL-3.0, source linked in `bin/README.md`) are
  bundled unmodified and run as external daemons.
- Custom binary with all dependencies statically linked: **No**.

Speech recognition is OpenAI's Whisper model (`small.en`, MIT), run
locally by Systran's faster-whisper (MIT) — a speech recognizer, not a
cloud service and not a chat LLM.

## Testing status

Developed and verified end-to-end on a Steam Deck running CachyOS Deckify
(Game Mode, Decky Loader): toggle mode and the L4+R4 push-to-talk both
confirmed typing live, with 13+ clean hold/release cycles logged. The
same Whisper stack also runs daily on a Bazzite laptop driven by a
Bluetooth Steam Controller (slash command ~3 s round-trip, sentences
~6–8 s). Stock SteamOS testing by the review team / community testers is
welcome — audio capture auto-detects `pw-record`, which ships with
SteamOS's PipeWire stack.

## Future improvements

- An optional larger model (Whisper large-v3-turbo) for Decks with
  RAM to spare.
- More languages — Whisper is multilingual; `small.en` is the
  English-only build, and the multilingual `small` is a one-line change.
- Optional single-paddle or remappable push-to-talk bindings.

## Credits

Created by **LinuxGmr and Asuka**.

Third-party components: Whisper (MIT, OpenAI), faster-whisper and
CTranslate2 (MIT, Systran), ydotool (AGPL-3.0, ReimuNotMoe), the Decky
plugin template (BSD-3-Clause, Steam Deck Homebrew).
See `LICENSE` and `bin/README.md`.

## License

BSD-3-Clause — see `LICENSE` (which also includes the Decky template's
original license, as required for store distribution).
