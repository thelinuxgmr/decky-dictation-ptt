# Bundled binaries

`ydotool` and `ydotoold` (v1.0.4) are from the ydotool project by ReimuNotMoe:

- Source: https://github.com/ReimuNotMoe/ydotool
- License: GNU AGPL-3.0 (see the upstream repository)

They are unmodified binaries (taken from the official CachyOS package of the
same upstream release) and are invoked as external programs by the plugin;
no ydotool code is linked into the plugin itself.

The speech engine is NOT in this repository either: on first use the
plugin installs faster-whisper 1.2.1 (MIT, Systran) from PyPI into a
private venv and downloads OpenAI's Whisper `small.en` model (MIT) from
the Hugging Face hub (see main.py). After that one setup, everything
runs locally and offline.
