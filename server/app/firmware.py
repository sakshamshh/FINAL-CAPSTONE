"""Firmware files served to the ESP32s for over-the-internet updates.

One .bin per device kind. Devices ask /info, compare the MD5 with what they run,
and download /bin when it differs. Files live in FIRMWARE_DIR; anything committed
to server/firmware/ survives redeploys, uploads from the HQ page last until the
next restart of the Render instance.
"""
from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import Dict, Optional, Tuple

KINDS = ("ambulance", "trafficlight")
MIN_BYTES = 100_000        # a real ESP32 app image is far bigger than this
MAX_BYTES = 2_000_000      # fits a 1.9 MB OTA slot
ESP_IMAGE_MAGIC = 0xE9


class FirmwareStore:
    def __init__(self, directory: str) -> None:
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self._cache: Dict[str, Tuple[Tuple[int, int], dict]] = {}

    def path(self, kind: str) -> Path:
        return self.dir / f"{kind}.bin"

    def info(self, kind: str) -> Optional[dict]:
        if kind not in KINDS:
            return None
        p = self.path(kind)
        if not p.is_file():
            return None
        st = p.stat()
        sig = (st.st_mtime_ns, st.st_size)
        hit = self._cache.get(kind)
        if hit and hit[0] == sig:
            return hit[1]
        info = {"md5": hashlib.md5(p.read_bytes()).hexdigest(), "size": st.st_size,
                "updated": int(st.st_mtime)}
        self._cache[kind] = (sig, info)
        return info

    def save(self, kind: str, data: bytes) -> dict:
        if kind not in KINDS:
            raise ValueError("unknown firmware kind")
        if not (MIN_BYTES <= len(data) <= MAX_BYTES):
            raise ValueError(f"file size {len(data)} bytes is outside {MIN_BYTES}-{MAX_BYTES}: "
                             "upload the app image from Export Compiled Binary (sketch.ino.bin)")
        if data[0] != ESP_IMAGE_MAGIC:
            raise ValueError("not an ESP32 app image (first byte must be 0xE9). "
                             "Use <sketch>.ino.bin, not the .merged.bin or .bootloader.bin")
        fd, tmp = tempfile.mkstemp(dir=self.dir, suffix=".part")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, self.path(kind))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        self._cache.pop(kind, None)
        return self.info(kind) or {}
