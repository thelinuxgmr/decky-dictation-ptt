"""
Decky Dictation PTT backend.

Self-contained edition of Decky Dictation PTT:

- On first use it builds a private Python venv in the plugin's runtime
  directory, installs faster-whisper (pinned below) from PyPI, and
  downloads OpenAI's Whisper "small.en" speech model (~460 MB) from the
  Hugging Face hub. After that one setup, dictation works completely
  offline: recognition runs on the Deck's CPU, nothing leaves the device.
- A bundled, private ydotoold provides /dev/uinput typing.
- The recognizer (dictation_engine.py) runs as the desktop session user
  so it can reach the microphone. It records while dictation is active
  and transcribes the whole utterance when it stops.
- Push-to-talk: a thread in this backend watches the Steam Deck
  controller's hidraw reports for the L4+R4 chord and starts/stops
  dictation while the chord is held. No systemd units, no files outside
  the plugin's own folders, no hardcoded usernames.
"""

import asyncio
import glob
import os
import pwd
import select
import shutil
import subprocess
import threading
import time

import decky

logger = decky.logger

PLUGIN_DIR = decky.DECKY_PLUGIN_DIR
RUNTIME_DIR = decky.DECKY_PLUGIN_RUNTIME_DIR
ASSETS_DIR = os.path.join(RUNTIME_DIR, "assets")
ENGINE_PATH = os.path.join(PLUGIN_DIR, "dictation_engine.py")
YDOTOOL_BIN = os.path.join(PLUGIN_DIR, "bin", "ydotool")
YDOTOOLD_BIN = os.path.join(PLUGIN_DIR, "bin", "ydotoold")
DAEMON_SOCKET = os.path.join(RUNTIME_DIR, "ydotoold.sock")
ENGINE_LOG = os.path.join(RUNTIME_DIR, "engine.log")

FASTER_WHISPER_VERSION = "1.2.1"
MODEL_NAME = "small.en"
VENV_DIR = os.path.join(ASSETS_DIR, "venv")
VENV_PYTHON = os.path.join(VENV_DIR, "bin", "python")
MODEL_DIR = os.path.join(ASSETS_DIR, "model")

# Push-to-talk chord. Steam Deck controller reports are 64 bytes; byte 13
# is the back-paddle bitfield (bit 1 = one paddle, bit 2 = the other), so
# the L4+R4 chord reads as both bits set. Streaks debounce press/release.
PTT_BYTE = 13
PTT_MASK = 0b110
PTT_ON_STREAK = 3
PTT_OFF_STREAK = 5
CONTROLLER_IDS = "000028DE:00001205"  # Valve Steam Deck controller


def _session_user() -> pwd.struct_passwd:
    """The interactive user is uid 1000 on SteamOS ('deck') and most installs."""
    try:
        return pwd.getpwuid(1000)
    except KeyError:
        return pwd.getpwuid(os.getuid())


def _user_env() -> dict:
    pw = _session_user()
    return {
        "HOME": pw.pw_dir,
        "USER": pw.pw_name,
        "LOGNAME": pw.pw_name,
        "XDG_RUNTIME_DIR": f"/run/user/{pw.pw_uid}",
        "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{pw.pw_uid}/bus",
        "PATH": "/usr/local/bin:/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
    }


def _run_setup_cmd(cmd: list, env: dict) -> None:
    result = subprocess.run(
        cmd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=1800,
        check=False,
    )
    if result.returncode != 0:
        tail = result.stdout.decode("utf-8", "replace")[-2000:]
        raise RuntimeError(f"setup command failed ({' '.join(cmd)}):\n{tail}")


class Plugin:
    def __init__(self):
        self._engine = None  # subprocess.Popen, runs as session user
        self._engine_owner = None  # "toggle" | "ptt"
        self._daemon = None  # ydotoold subprocess.Popen
        self._setup_state = "not_started"  # not_started|downloading|ready|error
        self._setup_detail = ""
        self._setup_lock = asyncio.Lock()
        self._loop = None
        self._ptt_thread = None
        self._stopping = False

    # ------------------------------------------------------------- lifecycle

    async def _main(self):
        self._loop = asyncio.get_event_loop()
        logger.info("Decky Dictation PTT backend started (store build)")
        if os.environ.get("DECKY_DICTATION_DISABLE_PTT") != "1":
            self._ptt_thread = threading.Thread(
                target=self._ptt_thread_main, name="ptt-watcher", daemon=True
            )
            self._ptt_thread.start()

    async def _unload(self):
        self._stopping = True
        await self._stop_engine()
        self._stop_daemon()
        logger.info("Decky Dictation PTT backend unloaded")

    # ----------------------------------------------------------------- setup

    def _setup_blocking(self) -> None:
        os.makedirs(ASSETS_DIR, exist_ok=True)
        env = _user_env()
        python3 = shutil.which("python3", path=env["PATH"]) or "/usr/bin/python3"
        if not os.path.exists(VENV_PYTHON):
            self._setup_detail = "creating the speech engine environment"
            _run_setup_cmd([python3, "-m", "venv", VENV_DIR], env)
            self._setup_detail = (
                "installing the Whisper speech engine "
                f"(faster-whisper {FASTER_WHISPER_VERSION}, one time)"
            )
            _run_setup_cmd(
                [
                    VENV_PYTHON,
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    f"faster-whisper=={FASTER_WHISPER_VERSION}",
                ],
                env,
            )
        model_ready = os.path.join(MODEL_DIR, ".model-ready")
        if not os.path.exists(model_ready):
            self._setup_detail = "downloading the Whisper speech model (~460 MB, one time)"
            os.makedirs(MODEL_DIR, exist_ok=True)
            _run_setup_cmd(
                [
                    VENV_PYTHON,
                    "-c",
                    "from faster_whisper import WhisperModel; "
                    f"WhisperModel({MODEL_NAME!r}, device='cpu', "
                    "compute_type='int8', "
                    f"download_root={MODEL_DIR!r})",
                ],
                env,
            )
            with open(model_ready, "w") as f:
                f.write(MODEL_NAME + "\n")
        self._setup_detail = ""

    async def _ensure_setup(self) -> bool:
        if self._setup_state == "ready":
            return True
        async with self._setup_lock:
            if self._setup_state == "ready":
                return True
            self._setup_state = "downloading"
            try:
                await asyncio.get_event_loop().run_in_executor(
                    None, self._setup_blocking
                )
                self._setup_state = "ready"
                logger.info("Decky Dictation PTT setup complete")
                return True
            except Exception as exc:
                self._setup_state = "error"
                self._setup_detail = str(exc)
                logger.exception("Decky Dictation PTT setup failed")
                return False

    # ---------------------------------------------------------------- daemon

    def _start_daemon(self) -> bool:
        if self._daemon and self._daemon.poll() is None:
            return True
        try:
            os.remove(DAEMON_SOCKET)
        except OSError:
            pass
        try:
            self._daemon = subprocess.Popen(
                [YDOTOOLD_BIN, "--socket-path", DAEMON_SOCKET],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            logger.exception("failed to launch ydotoold")
            return False
        for _ in range(50):
            if os.path.exists(DAEMON_SOCKET):
                try:
                    os.chmod(DAEMON_SOCKET, 0o666)
                except OSError:
                    pass
                return True
            if self._daemon.poll() is not None:
                logger.error("ydotoold exited during startup")
                return False
            time.sleep(0.1)
        logger.error("ydotoold socket did not appear")
        return False

    def _stop_daemon(self) -> None:
        if self._daemon and self._daemon.poll() is None:
            self._daemon.terminate()
            try:
                self._daemon.wait(timeout=3)
            except Exception:
                self._daemon.kill()
        self._daemon = None

    # ---------------------------------------------------------------- engine

    def _engine_running(self) -> bool:
        return self._engine is not None and self._engine.poll() is None

    async def _start_engine(self, owner: str) -> bool:
        if self._engine_running():
            return True
        if not await self._ensure_setup():
            return False
        if not self._start_daemon():
            self._setup_state = "error"
            self._setup_detail = "could not start the typing daemon (ydotoold)"
            return False
        pw = _session_user()
        env = _user_env()
        try:
            logf = open(ENGINE_LOG, "ab")
            self._engine = subprocess.Popen(
                [
                    VENV_PYTHON,
                    ENGINE_PATH,
                    "--model-dir",
                    MODEL_DIR,
                    "--model-name",
                    MODEL_NAME,
                    "--ydotool",
                    YDOTOOL_BIN,
                    "--socket",
                    DAEMON_SOCKET,
                ],
                stdout=logf,
                stderr=logf,
                stdin=subprocess.DEVNULL,
                env=env,
                user=pw.pw_uid,
                start_new_session=True,
            )
        except Exception:
            logger.exception("failed to launch dictation engine")
            return False
        self._engine_owner = owner
        await asyncio.sleep(0.5)
        if not self._engine_running():
            logger.error("dictation engine exited during startup; see engine.log")
            self._engine_owner = None
            return False
        logger.info(f"dictation engine started (owner={owner})")
        return True

    async def _stop_engine(self, owner_only: str = None) -> None:
        if owner_only and self._engine_owner not in (None, owner_only):
            return
        if self._engine and self._engine.poll() is None:
            self._engine.terminate()
            # The engine transcribes and types AFTER it gets the stop
            # signal (that's the whole Whisper flow), so give it real
            # time to finish before resorting to kill.
            for _ in range(300):
                if self._engine.poll() is not None:
                    break
                await asyncio.sleep(0.1)
            if self._engine.poll() is None:
                self._engine.kill()
        self._engine = None
        self._engine_owner = None

    # ------------------------------------------------------- frontend methods

    async def start_dictation(self) -> bool:
        logger.info("Decky Dictation PTT: start requested (toggle)")
        await self._start_engine("toggle")
        return self._engine_running()

    async def stop_dictation(self) -> bool:
        logger.info("Decky Dictation PTT: stop requested (toggle)")
        await self._stop_engine()
        return self._engine_running()

    async def toggle_dictation(self) -> bool:
        if self._engine_running():
            await self._stop_engine()
        else:
            await self._start_engine("toggle")
        return self._engine_running()

    async def dictation_running(self) -> bool:
        return self._engine_running()

    async def dictation_status(self) -> dict:
        return {
            "running": self._engine_running(),
            "setup": self._setup_state,
            "detail": self._setup_detail,
        }

    # -------------------------------------------------------------- push-to-talk

    def _call_async(self, coro) -> None:
        if self._loop is None:
            return
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        try:
            fut.result(timeout=90)
        except Exception:
            logger.exception("push-to-talk action failed")

    def _open_controllers(self) -> list:
        fds = []
        for uevent_path in glob.glob("/sys/class/hidraw/hidraw*/device/uevent"):
            try:
                with open(uevent_path) as f:
                    content = f.read()
            except OSError:
                continue
            if CONTROLLER_IDS not in content:
                continue
            dev = "/dev/" + uevent_path.split("/")[4]
            try:
                fds.append(os.open(dev, os.O_RDONLY | os.O_NONBLOCK))
            except OSError:
                continue
        return fds

    def _ptt_thread_main(self) -> None:
        logger.info("push-to-talk watcher running (L4+R4 chord)")
        while not self._stopping:
            fds = self._open_controllers()
            if not fds:
                time.sleep(5)
                continue
            held = False
            on_streak = 0
            off_streak = 0
            try:
                while not self._stopping:
                    ready, _, _ = select.select(fds, [], [], 0.5)
                    for fd in ready:
                        try:
                            data = os.read(fd, 64)
                        except BlockingIOError:
                            continue
                        if len(data) < PTT_BYTE + 1:
                            continue
                        value = data[PTT_BYTE]
                        if (value & PTT_MASK) == PTT_MASK:
                            on_streak += 1
                            off_streak = 0
                        else:
                            off_streak += 1
                            on_streak = 0
                        if not held and on_streak >= PTT_ON_STREAK:
                            held = True
                            logger.info("PTT HELD - dictation start")
                            self._call_async(self._start_engine("ptt"))
                        elif held and off_streak >= PTT_OFF_STREAK:
                            held = False
                            logger.info("PTT RELEASED - dictation stop")
                            self._call_async(self._stop_engine(owner_only="ptt"))
            except OSError:
                pass  # device went away; reopen below
            finally:
                for fd in fds:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            time.sleep(1)
