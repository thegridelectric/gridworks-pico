"""The firmware under CPython: the MicroPython stand-ins go first on
sys.path, the firmware folders after, and each test gets a fresh import of
the firmware modules, a fresh fake clock and a test API on a real port."""

import asyncio
import importlib
import json
import socket
import sys
import threading
from pathlib import Path

import pytest
from aiohttp import web

from pico_testapi import PicoApi

REPO = Path(__file__).resolve().parent.parent
for path in (
    REPO / "tests" / "micropython_stubs",
    REPO,
    REPO / "btu_meter",
    REPO / "tank_module",
):
    sys.path.insert(0, str(path))

FIRMWARE_MODULES = ("net", "async_btu_main", "tank_module_3_main")


class LiveApi:
    """The test API served from a thread, so the synchronous firmware can
    post to it over HTTP."""

    def __init__(self) -> None:
        self.api = PicoApi()
        self.loop = asyncio.new_event_loop()
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        self.ready = threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()
        self.ready.wait(5)

    def run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.serve())
        self.loop.run_forever()

    async def serve(self) -> None:
        runner = web.AppRunner(self.api.app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", self.port)
        await site.start()
        self.ready.set()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def stop(self) -> None:
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(5)


@pytest.fixture
def live_api():
    live = LiveApi()
    yield live
    live.stop()


@pytest.fixture
def pico_fs(tmp_path, monkeypatch, live_api):
    """A pico's filesystem: comms_config.json pointing at the live API,
    no app_config.json yet. The test runs with it as cwd, as main.py does."""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "comms_config.json").write_text(
        json.dumps(
            {
                "WifiOrEthernet": "wifi",
                "WifiName": "bench",
                "WifiPassword": "bench",
                "BaseUrl": live_api.base_url,
                "PicoBoardVariant": "PicoRaspberryWifi2040",
            }
        )
    )
    return tmp_path


@pytest.fixture
def firmware(pico_fs):
    """Fresh firmware modules and stand-ins for one test; returns the
    imported `net`, `async_btu_main` and `tank_module_3_main`."""
    for name in (*FIRMWARE_MODULES, "machine", "network", "utime", "urequests"):
        sys.modules.pop(name, None)
    mods = {name: importlib.import_module(name) for name in FIRMWARE_MODULES}
    return mods


def reboot(firmware):
    """A reboot keeps the watchdog scratch registers and the filesystem,
    and re-imports the firmware modules so module state starts over."""
    machine = sys.modules["machine"]
    scratch = dict(machine.mem32.words)
    for name in FIRMWARE_MODULES:
        sys.modules.pop(name, None)
    mods = {name: importlib.import_module(name) for name in FIRMWARE_MODULES}
    machine.mem32.words.update(scratch)
    return mods
