"""The aiohttp app: one handler for every pico route, driven by a
`Behavior`, recording every post it receives."""

import asyncio
import json
import time
from pathlib import Path
from typing import NamedTuple

from aiohttp import web
from pydantic import ValidationError

from pico_testapi.behavior import ApiMode, Behavior, CtSettings
from sema_snapshot.sema.base import SemaType, snake_to_pascal
from sema_snapshot.sema.codec import SemaCodec
from sema_snapshot.sema.enums.gw_str_enum import SemaEnum

PARAMS_ROUTES = ("ftp-box-params", "async-btu-params", "tank-module-params")
"""async-btu-params stays for picos on the fleet firmware that speak async.btu.params."""
FLOW_KEYS = ("FlowChannelName", "SendHz", "GallonsPerPulse", "AsyncCaptureDeltaGpmX100")
"""The Ftp Box params fields present iff ReadFlow."""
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
    """time.time() at receipt; sub-second because post timing is what the
    bench checks."""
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
        try:
            self.behavior = Behavior.model_validate(await request.json())
        except ValidationError as e:
            return web.Response(status=400, text=str(e))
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
            if route in ("ftp-box-params", "async-btu-params"):
                self.answer_flow(answer)
                self.answer_ct(answer)
            period = int(answer["CapturePeriodS"])
            answer["CaptureOffsetS"] = round(period - (time.time() % period), 1)
            return self.record(actor, route, payload, web.json_response(answer))
        if route == "code-update":
            if (
                self.behavior.CodeUpdate is None
                or actor not in self.behavior.CodeUpdateActors
            ):
                return self.record(
                    actor, route, payload, web.json_response(NO_CODE_UPDATE)
                )
            body = Path(self.behavior.CodeUpdate).read_bytes()
            return self.record(actor, route, payload, web.Response(body=body))
        return self.record(actor, route, payload, web.Response())

    def answer_flow(self, answer: dict) -> None:
        """Set the Ftp Box params answer's ReadFlow as the behaviour says."""
        if self.behavior.ReadFlow is None:
            return
        answer["ReadFlow"] = self.behavior.ReadFlow
        if not self.behavior.ReadFlow:
            for key in FLOW_KEYS:
                answer.pop(key, None)

    def answer_ct(self, answer: dict) -> None:
        """Set the Ftp Box params answer's CT as the behaviour says."""
        if self.behavior.ReadCt is None:
            return
        for key in CtSettings.model_fields:
            answer.pop(key, None)
        answer["ReadCt"] = self.behavior.ReadCt
        if self.behavior.ReadCt and self.behavior.Ct is not None:
            answer.update(self.behavior.Ct.model_dump())

    def validate(self, payload: dict) -> dict:
        """The post's PascalCase dict, validated through the codec against
        the snapshot."""
        try:
            decoded = self.codec.from_dict(payload, auto_upgrade=False)
        except Exception as e:
            raise ValueError(str(e)) from e
        assert isinstance(decoded, SemaType)
        refuse_unknown_enum_values(decoded, payload)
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


def refuse_unknown_enum_values(decoded: SemaType, payload: dict) -> None:
    """A sema decoder maps an enum value it does not know to the enum's
    default, so a later vocabulary reaches an older consumer. The bench
    is the other way round: the firmware under test SHALL post only
    values the vocabulary has, so a value that decoded to something other
    than itself is refused."""
    for field in type(decoded).model_fields:
        got = getattr(decoded, field)
        sent = payload.get(snake_to_pascal(field))
        if isinstance(got, SemaEnum):
            if sent != got.value:
                raise ValueError(
                    f"{snake_to_pascal(field)}: {sent!r} is not a value of {got.enum_name()}"
                )
        elif isinstance(got, list) and got and isinstance(got[0], SemaEnum):
            unknown = [s for s, g in zip(sent or [], got, strict=True) if s != g.value]
            if unknown:
                raise ValueError(
                    f"{snake_to_pascal(field)}: {unknown} are not values of {got[0].enum_name()}"
                )
