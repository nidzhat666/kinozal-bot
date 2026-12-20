"""Chromium (and its noVNC viewer) started on demand, stopped right after.

Nothing runs while the bot is idle. A tracker login starts a virtual screen
(Xvfb) and Chromium with the persistent profile, reads or earns the cookies,
and shuts everything down again. The noVNC viewer (x11vnc + websockify) only
starts when a human has to solve a captcha.

Chromium is launched by hand rather than through Playwright's ``launch``:
Playwright adds automation flags (``--enable-automation``, a webdriver
navigator) that Cloudflare spots. The bot attaches over CDP on localhost
instead, exactly like a person's browser would look.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import shutil
import signal
from pathlib import Path
from typing import TYPE_CHECKING

import httpx

from utilities.logger_utils import get_provider_logger

if TYPE_CHECKING:
    from collections.abc import Sequence

_START_TIMEOUT_SECONDS = 20.0
_STOP_TIMEOUT_SECONDS = 10.0

_logger = get_provider_logger("browser_runtime")


class BrowserStartError(Exception):
    """Chromium or the virtual screen did not come up."""


class BrowserRuntime:
    """Async context manager: Xvfb + Chromium for one login, then nothing."""

    def __init__(
        self,
        *,
        profile_dir: str,
        executable: str = "chromium",
        display: str = ":99",
        screen_size: tuple[int, int] = (1280, 900),
        cdp_port: int = 9222,
        vnc_password: str | None = None,
        novnc_port: int = 6080,
        novnc_web_root: str = "/usr/share/novnc",
        extra_args: Sequence[str] = (),
    ) -> None:
        self._profile_dir = Path(profile_dir)
        self._executable = executable
        self._display = display
        self._screen_size = screen_size
        self._cdp_port = cdp_port
        self._vnc_password = vnc_password
        self._novnc_port = novnc_port
        self._novnc_web_root = novnc_web_root
        self._extra_args = tuple(extra_args)
        # Without Xvfb (a developer's Mac) Chromium uses the real screen.
        self._use_xvfb = shutil.which("Xvfb") is not None
        self._processes: list[asyncio.subprocess.Process] = []
        self._chromium: asyncio.subprocess.Process | None = None
        self._viewer_started = False

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self._cdp_port}"

    async def __aenter__(self) -> BrowserRuntime:
        try:
            await self._start()
        except BaseException:
            await self.stop()
            raise
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stop()

    async def _start(self) -> None:
        # Never attach to someone else's browser that already holds the port.
        if await _port_in_use(self._cdp_port):
            raise BrowserStartError(f"Port {self._cdp_port} is already in use")
        env = dict(os.environ)
        if self._use_xvfb:
            width, height = self._screen_size
            display_number = self._display.lstrip(":")
            Path(f"/tmp/.X{display_number}-lock").unlink(missing_ok=True)
            await self._spawn(
                "Xvfb", self._display, "-screen", "0", f"{width}x{height}x24", "-nolisten", "tcp"
            )
            await self._wait_for(lambda: Path(f"/tmp/.X11-unix/X{display_number}").exists(), "Xvfb")
            env["DISPLAY"] = self._display

        self._profile_dir.mkdir(parents=True, exist_ok=True)
        for lock in ("SingletonLock", "SingletonSocket", "SingletonCookie"):
            (self._profile_dir / lock).unlink(missing_ok=True)

        width, height = self._screen_size
        args = [
            "--no-sandbox",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-dev-shm-usage",
            "--password-store=basic",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-background-timer-throttling",
            "--hide-crash-restore-bubble",
            "--disable-crash-reporter",
            "--disable-breakpad",
            f"--user-data-dir={self._profile_dir}",
            f"--remote-debugging-port={self._cdp_port}",
            "--remote-debugging-address=127.0.0.1",
            "--window-position=0,0",
            f"--window-size={width},{height}",
            "--lang=ru-RU",
            *self._extra_args,
            "about:blank",
        ]
        self._chromium = await self._spawn(self._executable, *args, env=env)
        await self._wait_for_cdp()
        _logger.info("Browser started")

    async def start_viewer(self) -> None:
        """Start noVNC so a human can see and click; idempotent."""
        if self._viewer_started or not self._use_xvfb:
            return
        if not self._vnc_password:
            raise BrowserStartError("VNC_PASSWORD is not set: refusing to expose noVNC")
        passwd = Path(f"/tmp/vnc-{os.getpid()}.passwd")
        proc = await asyncio.create_subprocess_exec(
            "x11vnc", "-storepasswd", self._vnc_password, str(passwd),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )  # fmt: skip
        await proc.wait()
        await self._spawn(
            "x11vnc", "-display", self._display, "-rfbauth", str(passwd), "-rfbport", "5900",
            "-localhost", "-forever", "-shared", "-quiet", "-noxdamage",
        )  # fmt: skip
        await self._spawn(
            "websockify", "--web", self._novnc_web_root, str(self._novnc_port), "localhost:5900"
        )
        self._viewer_started = True
        _logger.info("noVNC viewer started")

    async def stop(self) -> None:
        """Stop everything this runtime started.

        Chromium gets a few seconds to exit on its own first: the login closes
        it over CDP so that the cookies are written to the profile on disk.
        """
        if self._chromium is not None and self._chromium.returncode is None:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._chromium.wait(), _STOP_TIMEOUT_SECONDS)

        for process in reversed(self._processes):
            await _terminate(process)
        # Helpers that left the process group (e.g. a crash handler).
        with contextlib.suppress(Exception):
            sweep = await asyncio.create_subprocess_exec(
                "pkill", "-f", f"--user-data-dir={self._profile_dir}",
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )  # fmt: skip
            await sweep.wait()
        if self._processes:
            _logger.info("Browser stopped")
        self._processes.clear()
        self._chromium = None
        self._viewer_started = False

    async def _spawn(self, *command: str, env: dict[str, str] | None = None):
        process = await asyncio.create_subprocess_exec(
            *command,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            start_new_session=True,
        )
        self._processes.append(process)
        return process

    async def _wait_for(self, ready, what: str) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _START_TIMEOUT_SECONDS
        while not ready():
            if loop.time() > deadline:
                raise BrowserStartError(f"{what} did not start")
            await asyncio.sleep(0.1)

    async def _wait_for_cdp(self) -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _START_TIMEOUT_SECONDS
        async with httpx.AsyncClient(timeout=1.0) as client:
            while True:
                if self._chromium is not None and self._chromium.returncode is not None:
                    raise BrowserStartError(f"Chromium exited with {self._chromium.returncode}")
                try:
                    response = await client.get(f"{self.cdp_url}/json/version")
                    if response.status_code == 200:
                        return
                except httpx.HTTPError:
                    pass
                if loop.time() > deadline:
                    raise BrowserStartError("Chromium DevTools did not come up")
                await asyncio.sleep(0.2)


async def _port_in_use(port: int) -> bool:
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection("127.0.0.1", port), timeout=1.0
        )
    except (OSError, TimeoutError):
        return False
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    return True


async def _terminate(process: asyncio.subprocess.Process) -> None:
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), _STOP_TIMEOUT_SECONDS)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()
