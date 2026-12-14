"""What the panel's Payloads tab shows from the payloads folder (no HA imports, for the tests).

Every .bin / .elf directly in the folder, with its size and an optional picture: a .png, .jpg, .jpeg or .webp with the
same name before the extension (Linux-1gb.bin + Linux-1gb.png; upper / lower case doesn't matter). Payloads are plain
code with no name or icon inside, so the picture is the user's own file next to it. Only files whose real path is
directly in the folder count (a link that leads elsewhere is skipped, as `send_payload` refuses it), and a picture
over PICTURE_MAX_BYTES is skipped.
"""
from __future__ import annotations

import base64
import os
from pathlib import Path
import stat

PAYLOAD_SUFFIXES = (".bin", ".elf")
# in order of preference when one payload has several pictures
PICTURE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp"}
PICTURE_MAX_BYTES = 1024 * 1024
_HIDDEN = {"linux.bin"}
_RANK = {suffix: i for i, suffix in enumerate(PICTURE_TYPES)}


def _stat_inside(folder_real: str, path: Path) -> os.stat_result | None:
    """The file's stat if its real path is a regular file directly in the folder, else None."""
    real = os.path.realpath(path)
    if os.path.dirname(real) != folder_real:
        return None
    try:
        st = os.stat(real)
    except OSError:
        return None
    return st if stat.S_ISREG(st.st_mode) else None


def _version(st: os.stat_result) -> str:
    """Changes whenever the file is replaced or edited, so the panel knows to fetch the picture again."""
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def _scan(payload_dir: str) -> tuple[list[tuple[str, int]], dict[str, tuple[Path, os.stat_result]]]:
    """([(payload name, size)] by name, {name before the extension, lower case: (picture path, its stat)})."""
    folder = Path(payload_dir)
    folder.mkdir(parents=True, exist_ok=True)
    folder_real = os.path.realpath(folder)
    payloads: list[tuple[str, int]] = []
    pictures: dict[str, tuple[Path, os.stat_result]] = {}
    for entry in sorted(folder.iterdir(), key=lambda e: e.name):
        suffix = entry.suffix.lower()
        if suffix in PICTURE_TYPES:
            st = _stat_inside(folder_real, entry)
            if st is None or st.st_size > PICTURE_MAX_BYTES:
                continue
            key = entry.stem.lower()
            held = pictures.get(key)
            if held is None or _RANK[suffix] < _RANK[held[0].suffix.lower()]:
                pictures[key] = (entry, st)
        elif suffix in PAYLOAD_SUFFIXES and entry.name.lower() not in _HIDDEN:
            st = _stat_inside(folder_real, entry)
            if st is not None:
                payloads.append((entry.name, st.st_size))
    return payloads, pictures


def list_payloads(payload_dir: str) -> list[dict]:
    """[{name, size, picture}] by name; `picture` is the picture's version (see _version), or None without one."""
    payloads, pictures = _scan(payload_dir)
    out = []
    for name, size in payloads:
        held = pictures.get(Path(name).stem.lower())
        out.append({"name": name, "size": size, "picture": _version(held[1]) if held else None})
    return out


def read_picture(payload_dir: str, payload_name: str) -> dict | None:
    """{version, url}: the payload's picture as a data: URL, or None when the payload or its picture isn't there."""
    payloads, pictures = _scan(payload_dir)
    if payload_name not in {name for name, _size in payloads}:
        return None
    held = pictures.get(Path(payload_name).stem.lower())
    if held is None:
        return None
    path, st = held
    with open(path, "rb") as f:
        body = f.read(PICTURE_MAX_BYTES + 1)
    if len(body) > PICTURE_MAX_BYTES:
        return None
    kind = PICTURE_TYPES[path.suffix.lower()]
    return {"version": _version(st), "url": f"data:{kind};base64,{base64.b64encode(body).decode('ascii')}"}
