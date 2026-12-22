"""Private credential for the local DevStation gateway only."""
import os
from pathlib import Path
import re
import stat

LOCAL_GATEWAY = "ws://127.0.0.1:18789"


def gateway_token(url: str) -> str | None:
    if os.getenv("ADAPTIVE_LOCAL_GATEWAY") != "1":
        return os.getenv("OPENCLAW_GATEWAY_TOKEN")
    if url != LOCAL_GATEWAY:
        raise ValueError("Managed Adaptive requires the local Gateway.")
    path = Path.home() / ".openclaw/secrets/adaptive-gateway-token.txt"
    try:
        if path.resolve(strict=True) != path:
            raise ValueError("Invalid Gateway credential path.")
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_mode & 0o077 or info.st_nlink != 1):
                raise ValueError("Unsafe Gateway credential file.")
            data = stream.read(130)
        if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}\n?", data):
            raise ValueError("Invalid Gateway credential.")
        return data.strip().decode("ascii")
    except (OSError, RuntimeError):
        raise ValueError("Local Gateway credential unavailable.") from None
