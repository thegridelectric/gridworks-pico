"""The test API answers a pico as a scada would, in every mode."""

import json
import time
from pathlib import Path

import pytest
from aiohttp import ClientConnectionError
from aiohttp.test_utils import TestClient, TestServer

from pico_testapi import ApiMode, Behavior, CtSettings, PicoApi
from pico_testapi.server import NO_CODE_UPDATE

SAMPLES = Path(__file__).parent.parent / "sema_snapshot" / "sema" / "samples"


def sample(name: str) -> dict:
    return json.loads((SAMPLES / f"{name}.json").read_text())


def heartbeat(uptime_s: int = 3) -> dict:
    return {
        "HwUid": "pico_3a202a",
        "UptimeS": uptime_s,
        "ResetCause": "PowerOn",
        "TypeName": "pico.heartbeat",
        "Version": "000",
    }


@pytest.fixture
async def api():
    return PicoApi()


@pytest.fixture
async def client(api: PicoApi, aiohttp_client):
    return await aiohttp_client(api.app)


async def test_params_post_is_echoed_with_the_layout_values(
    api: PicoApi, client: TestClient
):
    api.behavior = Behavior(ParamsOverrides={"primary-btu": {"CapturePeriodS": 300}})
    post = sample("async.btu.params.100")
    r = await client.post("/primary-btu/async-btu-params", json=post)
    assert r.status == 200
    answer = await r.json()
    assert answer["Version"] == "100"
    assert answer["CapturePeriodS"] == 300
    assert 0 <= answer["CaptureOffsetS"] <= 300
    assert "ReadTemps" not in answer
    assert answer["HotChannelName"] == post["HotChannelName"]
    assert [p.type_name for p in api.posts()] == ["async.btu.params"]
    assert api.posts()[0].refused is None


async def test_params_answer_says_read_temps_either_way(
    api: PicoApi, client: TestClient
):
    for read_temps in (True, False):
        api.behavior = Behavior(ReadTemps=read_temps)
        r = await client.post(
            "/primary-btu/async-btu-params", json=sample("async.btu.params.110")
        )
        assert (await r.json())["ReadTemps"] is read_temps


BENCH_CT = CtSettings(
    CtFundamentalChannelName="primary-pump-fundamental",
    CtPlainChannelName="primary-pump-plain",
    CtDeviceType="YhdcSct013100",
    MainsHz=50,
    CtRatio=2000,
    CtPrimaryTurns=1,
    CtBurdenOhms=470,
    CtGainX1000=1000,
    AsyncCaptureDeltaCtMicroAmps=20000,
)


async def test_params_answer_turns_the_ct_on_with_its_settings(
    api: PicoApi, client: TestClient
):
    api.behavior = Behavior(ReadCt=True, Ct=BENCH_CT)
    r = await client.post(
        "/primary-btu/async-btu-params", json=sample("async.btu.params.120")
    )
    answer = await r.json()
    assert answer["ReadCt"] is True
    assert {k: answer[k] for k in CtSettings.model_fields} == BENCH_CT.model_dump()
    api.validate(answer)


async def test_params_answer_turning_the_ct_off_leaves_its_settings_out(
    api: PicoApi, client: TestClient
):
    api.behavior = Behavior(ReadCt=False)
    r = await client.post(
        "/primary-btu/async-btu-params", json=sample("async.btu.params.120")
    )
    answer = await r.json()
    assert answer["ReadCt"] is False
    assert not set(CtSettings.model_fields) & set(answer)
    api.validate(answer)


async def test_read_ct_without_settings_is_refused(client: TestClient):
    r = await client.post("/_behavior", json={"ReadCt": True})
    assert r.status == 400


async def test_tank_params_at_both_versions(client: TestClient):
    for name in ("tank.module.params.200", "tank.module.params.210"):
        r = await client.post("/buffer/tank-module-params", json=sample(name))
        assert r.status == 200, name
        assert (await r.json())["Version"] == sample(name)["Version"]


async def test_malformed_params_are_refused_and_recorded(
    api: PicoApi, client: TestClient
):
    post = sample("async.btu.params.100")
    post["CapturePeriodS"] = "60"
    r = await client.post("/primary-btu/async-btu-params", json=post)
    assert r.status == 400
    assert api.posts()[0].refused
    r = await client.post("/primary-btu/async-btu-params", data=b"not json")
    assert r.status == 400


async def test_pico_posts_decode_through_the_codec(api: PicoApi, client: TestClient):
    r = await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    assert r.status == 200
    bad = heartbeat()
    bad["ResetCause"] = "Cosmic"
    r = await client.post("/primary-btu/pico-heartbeat", json=bad)
    assert r.status == 400
    snapshot = {
        "HwUid": "pico_3a202a",
        "ChannelNameList": ["primary-flow"],
        "MeasurementList": [120],
        "UnitList": ["GpmTimes100"],
        "TypeName": "multichannel.snapshot",
        "Version": "000",
    }
    r = await client.post("/primary-btu/multichannel-snapshot", json=snapshot)
    assert r.status == 200
    snapshot["UnitList"] = ["GpmX100"]
    r = await client.post("/primary-btu/multichannel-snapshot", json=snapshot)
    assert r.status == 400
    snapshot["UnitList"] = ["GpmTimes100"]
    snapshot["ChannelNameList"] = ["Primary Flow"]
    r = await client.post("/primary-btu/multichannel-snapshot", json=snapshot)
    assert r.status == 400
    snapshot["ChannelNameList"] = ["primary-flow"]
    snapshot["UnitList"] = []
    r = await client.post("/primary-btu/multichannel-snapshot", json=snapshot)
    assert r.status == 400
    r = await client.post(
        "/new-pico",
        json={"HwUid": "pico_3a202a", "TypeName": "new.pico", "Version": "100"},
    )
    assert r.status == 200
    assert api.posts("new.pico")[0].actor is None


async def test_unknown_word_is_refused(client: TestClient):
    r = await client.post(
        "/primary-btu/microvolts", json={"TypeName": "no.such.word", "Version": "000"}
    )
    assert r.status == 400


async def test_code_update_is_served_only_to_named_actors(
    api: PicoApi, client: TestClient, tmp_path: Path
):
    post = {
        "HwUid": "pico_3a202a",
        "ActorNodeName": "primary-btu",
        "TypeName": "new.code",
        "Version": "100",
    }
    r = await client.post("/primary-btu/code-update", json=post)
    assert await r.json() == NO_CODE_UPDATE
    code = tmp_path / "main_update.py"
    code.write_bytes(b"print('hi')\n")
    r = await client.post("/_behavior", json={"CodeUpdate": str(code)})
    assert r.status == 400
    r = await client.post(
        "/_behavior",
        json={"CodeUpdate": str(code), "CodeUpdateActors": ["primary-btu"]},
    )
    assert r.status == 200
    r = await client.post("/primary-btu/code-update", json=post)
    assert await r.read() == b"print('hi')\n"
    tank = {**post, "ActorNodeName": "tank1"}
    r = await client.post("/tank1/code-update", json=tank)
    assert await r.json() == NO_CODE_UPDATE


async def test_not_found_mode(api: PicoApi, client: TestClient):
    api.behavior = Behavior(Mode=ApiMode.NotFound)
    r = await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    assert r.status == 404
    assert api.posts()[0].status == 404


async def test_slow_mode_waits(api: PicoApi, client: TestClient):
    api.behavior = Behavior(Mode=ApiMode.Slow, SlowS=0.3)
    t0 = time.monotonic()
    r = await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    assert r.status == 200
    assert time.monotonic() - t0 >= 0.3


async def test_drop_mode_closes_the_connection(api: PicoApi, client: TestClient):
    api.behavior = Behavior(Mode=ApiMode.Drop)
    with pytest.raises(ClientConnectionError):
        await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    assert api.posts()[0].status == 0


async def test_away_mode_refuses_then_returns(api: PicoApi, client: TestClient):
    r = await client.post("/_behavior", json={"Mode": "Away", "AwayS": 0.3})
    assert r.status == 200
    with pytest.raises(ClientConnectionError):
        await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    time.sleep(0.35)
    r = await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
    assert r.status == 200
    assert api.behavior.Mode is ApiMode.Ok


async def test_behavior_route_rejects_unknown_keys(client: TestClient):
    r = await client.post("/_behavior", json={"mode": "Ok"})
    assert r.status == 500 or r.status == 400


async def test_server_runs_on_a_port():
    api = PicoApi()
    server = TestServer(api.app)
    async with server:
        async with TestClient(server) as client:
            r = await client.post("/primary-btu/pico-heartbeat", json=heartbeat())
            assert r.status == 200
