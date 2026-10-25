"""Download a Whisper speech-to-text model once, pinned to a known revision (MIT licence):

    python -m scripts.download_voice_model                 # whisper-base (default, ~290 MB)
    python -m scripts.download_voice_model small           # whisper-small (~970 MB, slower, more accurate)

Then set VOICE_MODEL_PATH to the printed folder. After that no network is needed.
"""
import sys
from pathlib import Path

MODELS = {
    "base": ("openai/whisper-base", "e37978b90ca9030d5170a5c07aadb050351a65bb"),        # verified 2026-10-18
    "small": ("openai/whisper-small", None),
}
FILES = ["config.json", "generation_config.json", "preprocessor_config.json", "tokenizer*.json", "vocab.json",
         "merges.txt", "normalizer.json", "added_tokens.json", "special_tokens_map.json", "model.safetensors"]
ROOT = Path(__file__).resolve().parent.parent / "models"


def download(size: str = "base", target: Path | None = None) -> Path:
    from huggingface_hub import HfApi, snapshot_download
    repo, revision = MODELS[size]
    revision = revision or HfApi().model_info(repo).sha
    target = target or ROOT / f"whisper-{size}"
    path = Path(snapshot_download(repo, revision=revision, local_dir=str(target), allow_patterns=FILES))
    (path / "REVISION").write_text(revision, encoding="utf-8")
    print(f"Downloaded {repo}@{revision[:12]} to {path}")
    print(f"Set VOICE_MODEL_PATH={path}")
    return path


if __name__ == "__main__":
    size = sys.argv[1] if len(sys.argv) > 1 else "base"
    download(size, Path(sys.argv[2]) if len(sys.argv) > 2 else None)
