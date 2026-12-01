"""Build an explicit allowlist bundle; credentials and runtime data never enter it."""
from __future__ import annotations

import hashlib
import io
import json
import tarfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def build(destination: Path | None = None) -> Path:
    paths = [p for folder in ("bot", "core", "engines", "tests", "scripts")
             for p in (ROOT / folder).rglob("*") if p.is_file() and p.suffix in {".py", ".sh"}]
    paths += [ROOT / name for name in (
        "uploader.py", "requirements.txt", "requirements.lock.txt", "Dockerfile", "docker-compose.yml",
        "README.md", ".env.example", ".dockerignore", "VERSION", "pyproject.toml",
    )]
    content = {p.relative_to(ROOT).as_posix(): p.read_bytes().replace(b"\r\n", b"\n") for p in sorted(paths)}
    hashes = {name: hashlib.sha256(data).hexdigest() for name, data in content.items()}
    digest = hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()
    release = (ROOT / "VERSION").read_text().strip() + "-" + digest[:12]
    manifest = {"release": release, "built_at_utc": datetime.now(timezone.utc).isoformat(), "files": hashes}
    content["RELEASE.json"] = json.dumps(manifest, indent=2).encode()
    directory = destination or ROOT / "data" / "releases"
    directory.mkdir(parents=True, exist_ok=True)
    archive = directory / f"savebot-{release}.tar.gz"
    with tarfile.open(archive, "w:gz") as bundle:
        for name, data in content.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            bundle.addfile(info, io.BytesIO(data))
    return archive


if __name__ == "__main__":
    print(build())
