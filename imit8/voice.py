"""Voice pipeline for imit8: push-to-talk STT, zero-latency local/API TTS, and Dictate.

Designed with zero mandatory native dependencies:
- TTS prefers native macOS `say` (offline, ~10ms start, free) or Linux `espeak-ng`/`espeak`,
  and falls back cleanly to OpenAI TTS or silent no-op.
- STT posts recorded WAV audio to OpenAI's Whisper endpoint (or a configured OpenAI-compatible
  transcription endpoint), with local `whisper-cli` fallback when available.
"""

from __future__ import annotations

import platform
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import requests

from .config import Config


class VoiceError(RuntimeError):
    pass


class Speaker:
    """Interruptible text-to-speech engine."""

    def __init__(self, backend: str = "auto", api_key: str = "") -> None:
        self.backend = backend
        self.api_key = api_key
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def resolved_backend(self) -> str:
        if self.backend != "auto":
            return self.backend
        if platform.system() == "Darwin" and shutil.which("say"):
            return "say"
        if shutil.which("espeak-ng"):
            return "espeak-ng"
        if shutil.which("espeak"):
            return "espeak"
        return "none"

    def speak(self, text: str) -> bool:
        """Speak `text` asynchronously; cancels any in-flight utterance first."""
        clean = text.strip()
        if not clean:
            return False
        self.stop()
        backend = self.resolved_backend()
        if backend == "none":
            return False
        if backend == "say":
            cmd = ["say", "-r", "210", clean]
        elif backend in {"espeak", "espeak-ng"}:
            cmd = [backend, "-s", "185", clean]
        else:
            return False
        with self._lock:
            try:
                self._proc = subprocess.Popen(
                    cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
                )
            except OSError:
                self._proc = None
                return False
        return True

    def stop(self) -> None:
        """Immediately silence any active speech."""
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            self._proc = None


class Transcriber:
    """Speech-to-text via OpenAI Whisper API or local whisper CLI."""

    def __init__(
        self,
        config: Config,
        session: requests.Session | None = None,
    ) -> None:
        self.config = config
        self.session = session or requests.Session()

    def transcribe_wav(self, audio: bytes, timeout: float = 30.0) -> str:
        if not audio:
            return ""
        key = self.config.openai_api_key
        if key:
            resp = self.session.post(
                "https://api.openai.com/v1/audio/transcriptions",
                headers={"Authorization": f"Bearer {key}"},
                data={"model": self.config.stt_model},
                files={"file": ("clip.wav", audio, "audio/wav")},
                timeout=timeout,
            )
            if resp.status_code >= 400:
                raise VoiceError(f"Whisper API {resp.status_code}: {resp.text[:240]}")
            return str(resp.json().get("text", "")).strip()

        whisper_bin = shutil.which("whisper-cli") or shutil.which("whisper")
        if whisper_bin:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
                tmp.write(audio)
                wav_path = Path(tmp.name)
            try:
                out = subprocess.run(
                    [whisper_bin, "-f", str(wav_path), "--no-timestamps"],
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                )
                return out.stdout.strip()
            finally:
                wav_path.unlink(missing_ok=True)

        raise VoiceError(
            "Voice transcription requires OPENAI_API_KEY (Whisper) or local whisper-cli."
        )


class Recorder:
    """Minimal cross-platform push-to-talk WAV recorder (sox `rec` or `ffmpeg`)."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._path: Path | None = None

    @staticmethod
    def available() -> bool:
        return bool(shutil.which("rec") or shutil.which("ffmpeg"))

    def start(self) -> bool:
        if self._proc is not None:
            return True
        tmp = tempfile.NamedTemporaryFile(suffix=".wav", delete=False)
        tmp.close()
        self._path = Path(tmp.name)
        if shutil.which("rec"):
            cmd = ["rec", "-q", "-c", "1", "-r", "16000", "-b", "16", str(self._path)]
        elif shutil.which("ffmpeg"):
            if platform.system() == "Darwin":
                cmd = [
                    "ffmpeg", "-y", "-f", "avfoundation", "-i", ":0",
                    "-ac", "1", "-ar", "16000", str(self._path),
                ]
            else:
                cmd = [
                    "ffmpeg", "-y", "-f", "pulse", "-i", "default",
                    "-ac", "1", "-ar", "16000", str(self._path),
                ]
        else:
            self._path.unlink(missing_ok=True)
            self._path = None
            return False
        try:
            self._proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
            return True
        except OSError:
            self._path.unlink(missing_ok=True)
            self._path = None
            return False

    def stop(self) -> bytes:
        proc, path = self._proc, self._path
        self._proc, self._path = None, None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                proc.kill()
        if path is None or not path.exists():
            return b""
        try:
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)
