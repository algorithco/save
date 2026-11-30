"""Prepare an extractor dependency candidate without modifying the active environment."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parent.parent


def main() -> None:
    output = ROOT / "data"
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="extractor-candidate-", dir=output) as directory:
        candidate = Path(directory)
        subprocess.run([sys.executable, "-m", "venv", str(candidate / "venv")], check=True)
        executable = candidate / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        subprocess.run([str(executable), "-m", "pip", "install", "-r", str(ROOT / "requirements.lock.txt")], check=True)
        subprocess.run([str(executable), "-m", "pip", "install", "--upgrade", "yt-dlp[default]", "gallery-dl"], check=True)
        env = {**os.environ, "DATA_DIR": str(candidate / "data"), "BOT_TOKEN": "", "BOT_API_URL": "",
               "YTDLP_COOKIES": "", "YTDLP_YOUTUBE_COOKIES": "", "PYTHONDONTWRITEBYTECODE": "1"}
        subprocess.run([str(executable), "-B", "-m", "unittest", "discover", "-s", "tests", "-q"],
                       cwd=ROOT, env=env, check=True)
        lock = subprocess.check_output([str(executable), "-m", "pip", "freeze"], text=True)
        path = output / "requirements.candidate.txt"
        path.write_text(lock, encoding="utf-8")
        print(f"Candidate saved: {path}. Verify live source access, then build a new release.")


if __name__ == "__main__":
    main()
