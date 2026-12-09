from __future__ import annotations

import io

from PIL import Image

from stashbot.modules.vault.crypto import KdfParams

# Minimal Argon2id cost so tests stay fast (production default: 64 MiB, t=3).
FAST_KDF = KdfParams(memory_kib=64, iterations=1, lanes=1)
PASSPHRASE = "correct horse battery staple"


def jpeg_bytes(size: tuple[int, int] = (800, 600)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(out, format="JPEG")
    return out.getvalue()
