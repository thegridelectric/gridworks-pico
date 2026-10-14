"""The aiohttp app: one handler for every pico route, driven by a
`Behavior`, recording every post it receives."""

import asyncio
import json
import time
from pathlib import Path
from typing import NamedTuple

from aiohttp import web

from pico_testapi.behavior import ApiMode, Behavior
from pico_testapi.interim_words import INTERIM_WORDS
from sema_snapshot.sema.codec import SemaCodec

PARAMS_ROUTES = ("async-btu-params", "tank-module-params")
PICO_ROUTES = (
    "pico-heartbeat",
    "multichannel-snapshot",
    "microvolts",
    "code-update",
    *PARAMS_ROUTES,
)
NO_CODE_UPDATE = {"TypeName": "no.code.update", "Version": "000"}
"""The JSON body `code-update` answers when nothing is pending; the
firmware tells it from code by its leading brace."""


class Received(NamedTuple):
    """One post as the API saw it."""

    at_s: float
    """time.time() at receipt; sub-second because the recovery chain's
    timing is what the bench checks."""
    actor: str | None
    """The actor node name in the path; None for `new-pico`."""
    route: str
    type_name: str | None
    version: str | None
    status: int
    """The HTTP status answered, or 0 when the connection was dropped."""
    refused: str | None
    """Why a 400 was answered; None when the post validated."""
    payload: dict


class PicoApi:
    def __init__(self, behavior: Behavior | None = None) -> None:
        self.behavior = behavior or Behavior()
        self.received: list[Received] = []
        self.codec = SemaCodec()
        self.app = web.Application()
        self.app.router.add_post("/_behavior", self.set_behavior)
        self.app.router.add_post("/new-pico", self.new_pico)
        for route in PICO_ROUTES:
            self.app.router.add_post(f"/{{actor}}/{route}", self.pico_post)
        self.away_until_s: float = 0.0

    # -- behaviour -----------------------------------------------------

    async def set_behavior(self, request: web.Request) -> web.Response:
        self.behavior = Behavior.model_validate(await request.json())
        if self.behavior.Mode is ApiMode.Away:
            self.away_until_s = time.time() + self.behavior.AwayS
        return web.json_response(self.behavior.model_dump(mode="json"))

    def posts(self, type_name: str | None = None) -> list[Received]:
        if type_name is None:
            return list(self.received)
        return [r for r in self.received if r.type_name == type_name]

    # -- routes ----------------------------------------------------------

    async def new_pico(self, request: web.Request) -> web.Response:
        return await self.answer(request, None, "new-pico")

    async def pico_post(self, request: web.Request) -> web.Response:
        return await self.answer(
            request, request.match_info["actor"], request.path.rsplit("/", 1)[1]
        )

    async def answer(
        self, request: web.Request, actor: str | None, route: str
    ) -> web.Response:
        if self.behavior.Mode is ApiMode.Away and time.time() < self.away_until_s:
            return self.drop(request, actor, route, {})
        if self.behavior.Mode is ApiMode.Away:
            self.behavior = self.behavior.model_copy(update={"Mode": ApiMode.Ok})
        raw = await request.text()
        try:
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("body is not a JSON object")
        except ValueError as e:
            return self.record(actor, route, {}, web.Response(status=400), str(e))
        if self.behavior.Mode is ApiMode.Drop:
            return self.drop(request, actor, route, payload)
        if self.behavior.Mode is ApiMode.NotFound:
            return self.record(actor, route, payload, web.Response(status=404))
        if self.behavior.Mode is ApiMode.Slow:
            await asyncio.sleep(self.behavior.SlowS)
        try:
            decoded = self.validate(payload)
        except ValueError as e:
            return self.record(actor, route, payload, web.Response(status=400), str(e))
        if route in PARAMS_ROUTES:
            answer = {**decoded, **self.behavior.ParamsOverrides.get(actor or "", {})}
            if self.behavior.ReadTemps is not None:
                answer["ReadTemps"] = self.behavior.ReadTemps
            period = int(answer["CapturePeriodS"])
            answer["CaptureOffsetS"] = round(period - (time.time() % period), 1)
            return self.record(actor, route, payload, web.json_response(answer))
        if route == "code-update":
            if self.behavior.CodeUpdate is None:
                return self.record(
                    actor, route, payload, web.json_response(NO_CODE_UPDATE)
                )
            body = Path(self.behavior.CodeUpdate).read_bytes()
            return self.record(actor, route, payload, web.Response(body=body))
        return self.record(actor, route, payload, web.Response())

    def validate(self, payload: dict) -> dict:
        """The post's PascalCase dict, validated: through the codec for a
        word in the snapshot, through the interim model otherwise."""
        type_name = payload.get("TypeName")
        if isinstance(type_name, str) and type_name in INTERIM_WORDS:
            INTERIM_WORDS[type_name].model_validate(payload)
            return dict(payload)
        try:
            decoded = self.codec.from_dict(payload, auto_upgrade=False)
        except Exception as e:
            raise ValueError(str(e)) from e
        return decoded.to_dict()

    def drop(
        self, request: web.Request, actor: str | None, route: str, payload: dict
    ) -> web.Response:
        self.record(actor, route, payload, web.Response(status=0))
        if request.transport is not None:
            request.transport.close()
        raise ConnectionResetError("dropped by behavior")

    def record(
        self,
        actor: str | None,
        route: str,
        payload: dict,
        response: web.Response,
        refused: str | None = None,
    ) -> web.Response:
        type_name = payload.get("TypeName")
        version = payload.get("Version")
        self.received.append(
            Received(
                at_s=time.time(),
                actor=actor,
                route=route,
                type_name=type_name if isinstance(type_name, str) else None,
                version=version if isinstance(version, str) else None,
                status=response.status,
                refused=refused,
                payload=payload,
            )
        )
        return response
