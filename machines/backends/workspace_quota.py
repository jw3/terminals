"""Enroll only an already recorded home in the operator's filesystem quota."""

import asyncio
import re

from machines.backends.errors import ManagedError
from machines.config import settings


async def ensure_workspace_quota(key, identity):
    if not settings.virtman_workspace_limit_mib:
        return
    if not re.fullmatch(r"[0-9a-f]{32}", key):
        raise ManagedError("ownership_conflict")
    try:
        proc = await asyncio.create_subprocess_exec(
            "/usr/bin/sudo", "-n", "/usr/local/sbin/virtman-workspace-quota",
            key, str(identity[0]), str(identity[1]), str(settings.virtman_workspace_limit_mib),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            async with asyncio.timeout(10):
                if not await proc.wait():
                    return
        finally:
            if proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await proc.wait()
    except (OSError, TimeoutError):
        pass
    raise ManagedError("storage_failed", "Check the workspace filesystem project quota before starting this guest.")
