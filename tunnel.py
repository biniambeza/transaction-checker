"""Automatic HTTPS tunnel for the Telegram Mini App dashboard using cloudflared."""
from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
import urllib.request
from pathlib import Path

import config

log = logging.getLogger(__name__)

_RELEASES = "https://github.com/cloudflare/cloudflared/releases/latest/download/"
if os.name == "nt":
    CLOUDFLARED_NAME, CLOUDFLARED_URL = "cloudflared.exe", _RELEASES + "cloudflared-windows-amd64.exe"
else:  # Linux server (e.g. Oracle Cloud ARM or a normal x86 VPS)
    import platform
    _arch = "arm64" if platform.machine().lower() in ("aarch64", "arm64") else "amd64"
    CLOUDFLARED_NAME, CLOUDFLARED_URL = "cloudflared", _RELEASES + f"cloudflared-linux-{_arch}"

# Background task that keeps draining cloudflared's stderr so its pipe buffer never
# fills up (a full pipe blocks cloudflared and freezes the tunnel). Kept in a module
# global so it isn't garbage-collected.
_drain_task: asyncio.Task | None = None


def get_cloudflared_path() -> Path | None:
    local = config.BASE_DIR / CLOUDFLARED_NAME
    if local.is_file():
        return local
    which = shutil.which("cloudflared")
    if which:
        return Path(which)
    return None


def ensure_cloudflared() -> Path | None:
    path = get_cloudflared_path()
    if path:
        return path
    target = config.BASE_DIR / CLOUDFLARED_NAME
    log.info("Downloading cloudflared for Telegram WebApp dashboard...")
    try:
        urllib.request.urlretrieve(CLOUDFLARED_URL, target)
        if os.name != "nt":
            target.chmod(0o755)
        return target
    except Exception as e:
        log.warning("Could not download cloudflared: %s", e)
        return None


async def start_tunnel(port: int = 8080) -> tuple[asyncio.subprocess.Process | None, str | None]:
    exe = ensure_cloudflared()
    if not exe:
        return None, None

    log.info("Starting HTTPS tunnel via cloudflared for port %d...", port)
    try:
        proc = await asyncio.create_subprocess_exec(
            str(exe), "tunnel", "--url", f"http://127.0.0.1:{port}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except Exception as e:
        log.warning("Failed to start cloudflared process: %s", e)
        return None, None

    url = None
    for _ in range(60):
        try:
            line = await asyncio.wait_for(proc.stderr.readline(), timeout=15.0)
        except asyncio.TimeoutError:
            break
        if not line:
            break
        text = line.decode("utf-8", "ignore")
        m = re.search(r"https://[a-zA-Z0-9-]+\.trycloudflare\.com", text)
        if m:
            url = m.group(0).strip()
            break

    if url:
        log.info("✅ Tunnel active: %s", url)
    else:
        log.warning("Could not obtain trycloudflare URL from cloudflared.")

    global _drain_task
    _drain_task = asyncio.create_task(_drain_stderr(proc), name="cloudflared-stderr-drain")
    return proc, url


async def _drain_stderr(proc: asyncio.subprocess.Process) -> None:
    """Read cloudflared's log output until EOF so the pipe never blocks the process."""
    try:
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "ignore").rstrip()
            if not text:
                continue
            if " ERR " in text or " WRN " in text or "error" in text.lower():
                log.info("cloudflared: %s", text)
            else:
                log.debug("cloudflared: %s", text)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        log.warning("Stopped reading cloudflared output: %s", e)
        return
    try:
        rc = await asyncio.wait_for(proc.wait(), timeout=5.0)
    except asyncio.TimeoutError:
        rc = proc.returncode
    log.warning("cloudflared tunnel stopped (exit code %s) — the dashboard URL is no longer reachable.", rc)


async def close_tunnel(proc: asyncio.subprocess.Process | None) -> None:
    global _drain_task
    if _drain_task is not None:
        _drain_task.cancel()
        try:
            await _drain_task
        except (asyncio.CancelledError, Exception):
            pass
        _drain_task = None
    if not proc:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=3.0)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass

