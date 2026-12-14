#!/usr/bin/env python3
"""Package the code that each instance downloads on first boot.

Writes infra/build/listener.tar.gz and infra/build/gameserver.tar.gz.

Optional extras, picked up only if they exist:
  resourcepack/               zipped to resource-pack.zip; the listener serves it on port 25565
  gameserver/server-icon.png  64x64 server-list icon
"""

import hashlib
import io
import os
import tarfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "infra", "build")
PACK_DIR = os.path.join(ROOT, "resourcepack")
PACK_NAME = "resource-pack.zip"

BUNDLES = {
    "listener.tar.gz": {
        "listener/listener.py": "listener/listener.py",
        "listener/mcproto.py": "listener/mcproto.py",
        "listener/mojang.py": "listener/mojang.py",
        "listener/access.py": "listener/access.py",
        "listener/setup.sh": "listener/setup.sh",
        "listener/mc-listener.service": "listener/mc-listener.service",
        "listener/trial.py": "experiment/trial.py",
        "listener/analyze.py": "experiment/analyze.py",
    },
    "gameserver.tar.gz": {
        f"gameserver/{f}": f"gameserver/{f}"
        for f in ("setup.sh", "start.sh", "mc-cmd", "fetch_paper.py", "minecraft.service", "init-commands.sh",
                  "publish_access.py", "sleepwake-publish-access.service", "sleepwake-publish-access.timer")
    },
}


def build_pack() -> tuple[str, str] | None:
    """Zip resourcepack/ with fixed timestamps so the SHA-1 only changes when content does.
    Returns None when there is no resourcepack/ folder (the default)."""
    if not os.path.isfile(os.path.join(PACK_DIR, "pack.mcmeta")):
        return None
    path = os.path.join(OUT, PACK_NAME)
    os.makedirs(OUT, exist_ok=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for dirpath, _, files in sorted(os.walk(PACK_DIR)):
            for f in sorted(files):
                full = os.path.join(dirpath, f)
                info = zipfile.ZipInfo(os.path.relpath(full, PACK_DIR).replace(os.sep, "/"), (2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                with open(full, "rb") as fh:
                    z.writestr(info, fh.read())
    with open(path, "rb") as fh:
        sha1 = hashlib.sha1(fh.read()).hexdigest()
    return path, sha1


def pack_sha1() -> str:
    """SHA-1 of the resource pack, or '' when there is none."""
    pack = build_pack()
    return pack[1] if pack else ""


def build() -> dict[str, str]:
    os.makedirs(OUT, exist_ok=True)
    pack = build_pack()
    if pack:
        print(f"built {pack[0]} (sha1 {pack[1]})")
        BUNDLES["listener.tar.gz"]["listener/" + PACK_NAME] = os.path.relpath(pack[0], ROOT)
    if os.path.isfile(os.path.join(ROOT, "gameserver", "server-icon.png")):
        BUNDLES["gameserver.tar.gz"]["gameserver/server-icon.png"] = "gameserver/server-icon.png"
    paths = {}
    for name, files in BUNDLES.items():
        path = os.path.join(OUT, name)
        with tarfile.open(path, "w:gz") as tar:
            for arc, src in files.items():
                with open(os.path.join(ROOT, src), "rb") as fh:
                    data = fh.read()
                if src.endswith((".sh", ".py", ".service", ".timer", "mc-cmd")):
                    data = data.replace(b"\r\n", b"\n")  # a Windows checkout has CRLF; Linux needs LF
                info = tarfile.TarInfo(arc)
                info.size = len(data)
                info.mode = 0o755 if src.endswith((".sh", ".py", "mc-cmd")) else 0o644
                tar.addfile(info, io.BytesIO(data))
        paths[name] = path
        print(f"built {path} ({os.path.getsize(path)} bytes)")
    return paths


if __name__ == "__main__":
    build()
