r"""Transcribes a voice note to text, entirely on this computer (local Whisper).

Optional: only needed for voice notes. The model is read from disk with the
network switched off: transcription uses no outside service.

    whisper-venv\Scripts\python.exe transcribe.py <audio file>
    whisper-venv\Scripts\python.exe transcribe.py --download    (first install of the model)
"""
import os
import pathlib
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import common as c  # noqa: E402

MODELS = HERE / "whisper-models"
MODEL = c.setting("WHISPER_MODEL", "large-v3-turbo")
# Words Whisper doesn't know (names, products): it will spell them this way.
VOCABULARY = c.setting("WHISPER_VOCABULARY", "Claude, Claude Code, Telegram, GitHub.")

# pip-installed CUDA DLLs are not on the PATH on Windows.
nvidia = HERE / "whisper-venv" / "Lib" / "site-packages" / "nvidia"
for sub in ("cublas", "cudnn"):
    d = nvidia / sub / "bin"
    if d.is_dir():
        os.add_dll_directory(str(d))
        os.environ["PATH"] = str(d) + os.pathsep + os.environ.get("PATH", "")

if "--download" not in sys.argv:
    os.environ["HF_HUB_OFFLINE"] = "1"  # never any network during a transcription

from faster_whisper import WhisperModel  # noqa: E402


def load():
    try:
        return WhisperModel(MODEL, device="cuda", compute_type="float16", download_root=str(MODELS))
    except Exception:
        return WhisperModel(MODEL, device="cpu", compute_type="int8", download_root=str(MODELS))


def main():
    if "--download" in sys.argv:
        WhisperModel(MODEL, device="cpu", compute_type="int8", download_root=str(MODELS))
        print("model ready")
        return
    if len(sys.argv) < 2:
        sys.exit("usage: transcribe.py <audio file>")
    model = load()
    segments, _ = model.transcribe(sys.argv[1], beam_size=5, vad_filter=True,
                                   initial_prompt=VOCABULARY)
    text = " ".join(s.text.strip() for s in segments).strip()
    sys.stdout.buffer.write(text.encode("utf-8"))


if __name__ == "__main__":
    main()
