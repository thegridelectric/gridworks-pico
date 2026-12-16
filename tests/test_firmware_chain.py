"""The connectivity chain of section 1, driven end to end against the
test API: heartbeat first at boot, failures counted on the API's answer,
rebuild after two, self-reset after two more with the scratch marker and
count, backoff by the count, and the count cleared by the first 200."""

import json
import sys

import pytest

from pico_testapi import ApiMode, Behavior, CtSettings
from tests.conftest import reboot


def tick_heartbeat(firmware, meter):
    """One heartbeat period: the timer marks a heartbeat due and the main
    loop runs once."""
    sys.modules["utime"].advance(firmware["net"].HEARTBEAT_PERIOD_S)
    meter.heartbeat.timer.fire()
    meter.loop_once()


def test_boot_heartbeats_before_the_boot_posts(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    routes = [r.route for r in live_api.api.posts()]
    assert routes[:3] == ["pico-heartbeat", "code-update", "async-btu-params"]
    beat = live_api.api.posts("pico.heartbeat")[0]
    assert beat.refused is None
    assert beat.payload["ResetCause"] == "PowerOn"
    assert beat.payload["UptimeS"] == 0
    assert meter.heartbeat.timer.period == firmware["net"].HEARTBEAT_PERIOD_S * 1000


def test_the_site_country_is_set_before_the_wifi_joins(firmware, live_api, pico_fs):
    comms = json.loads((pico_fs / "comms_config.json").read_text())
    (pico_fs / "comms_config.json").write_text(json.dumps(comms | {"Country": "GB"}))
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    assert sys.modules["network"].country_code == "GB"
    assert meter.link.is_up()


def test_wifi_power_saving_is_off(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    network = sys.modules["network"]
    assert meter.link.nic.settings["pm"] == network.WLAN.PM_NONE


def test_without_a_country_the_radio_keeps_its_default(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    assert sys.modules["network"].country_code is None


def test_a_wifi_heartbeat_carries_the_signal_strength(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    beat = live_api.api.posts("pico.heartbeat")[0]
    assert beat.refused is None
    assert beat.version == "001"
    assert beat.payload["RssiDbm"] == -74


def test_a_wired_heartbeat_has_no_signal_strength(firmware, live_api, pico_fs):
    comms = json.loads((pico_fs / "comms_config.json").read_text())
    (pico_fs / "comms_config.json").write_text(
        json.dumps(
            {
                "WifiOrEthernet": "ethernet",
                "BaseUrl": comms["BaseUrl"],
                "PicoBoardVariant": "PicoWiznetEth2040",
            }
        )
    )
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    beat = live_api.api.posts("pico.heartbeat")[0]
    assert beat.refused is None
    assert "RssiDbm" not in beat.payload


def test_params_120_validate_and_a_fresh_pico_is_flow_only(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    params = live_api.api.posts("async.btu.params")[0]
    assert params.refused is None
    assert params.version == "120"
    assert params.payload["ReadTemps"] is False
    assert params.payload["ReadCt"] is False
    assert "HotChannelName" not in params.payload
    assert "MainsHz" not in params.payload
    assert params.payload["MacAddress"] == "28:cd:c1:0f:3a:20"
    assert params.payload["FirmwareCommit"] == "unstamped"
    assert meter.hot is None and meter.cold is None
    assert meter.adc is None, "a flow-only meter does not start the ADC"
    meter.measure(None)
    assert meter.hot is None, "a flow-only meter does not read its thermistors"


def test_a_late_params_answer_turning_temps_on_is_saved_then_resets(
    firmware, live_api, pico_fs
):
    machine = sys.modules["machine"]
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    live_api.api.behavior = Behavior(
        ReadTemps=True,
        ParamsOverrides={
            "primary-btu": {
                "HotChannelName": "hp-lwt",
                "ColdChannelName": "hp-ewt",
                "ThermistorBeta": 3977,
                "AsyncCaptureDeltaCelsiusX100": 20,
            }
        },
    )
    with pytest.raises(machine.ResetRequestedError):
        meter.update_app_config(late=True)
    saved = json.loads((pico_fs / "app_config.json").read_text())
    assert saved["ReadTemps"] is True and saved["HotChannelName"] == "hp-lwt"
    net = firmware["net"]
    assert machine.mem32[net.watchdog_scratch_addr(0)] == net.SELF_RESET_MARKER
    assert machine.mem32[net.watchdog_scratch_addr(1)] == 0, (
        "a params reset does not count toward the backoff"
    )

    mods = reboot(firmware)
    meter = mods["async_btu_main"].AsyncBtuMeter()
    assert meter.reset_cause == "SelfReset"
    assert meter.read_temps is True
    params = meter.current_async_btu_params()
    assert params["HotChannelName"] == "hp-lwt" and params["ThermistorBeta"] == 3977


def test_a_params_answer_turns_the_ct_on_then_off(firmware, live_api, pico_fs):
    machine = sys.modules["machine"]
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    ct = CtSettings(
        CtFundamentalChannelName="primary-pump-fundamental",
        CtPlainChannelName="primary-pump-plain",
        MainsHz=50,
        CtRatio=2000,
        CtPrimaryTurns=1,
        CtBurdenOhms=470,
        CtGainX1000=1000,
        AsyncCaptureDeltaCtMicroAmps=20000,
    )
    live_api.api.behavior = Behavior(ReadCt=True, Ct=ct)
    with pytest.raises(machine.ResetRequestedError):
        meter.update_app_config(late=True)
    saved = json.loads((pico_fs / "app_config.json").read_text())
    assert saved["ReadCt"] is True and saved["MainsHz"] == 50

    meter = reboot(firmware)["async_btu_main"].AsyncBtuMeter()
    assert meter.read_ct is True
    params = meter.current_async_btu_params()
    assert {k: params[k] for k in CtSettings.model_fields} == ct.model_dump()

    live_api.api.behavior = Behavior(ReadCt=False)
    with pytest.raises(machine.ResetRequestedError):
        meter.update_app_config(late=True)
    saved = json.loads((pico_fs / "app_config.json").read_text())
    assert saved["ReadCt"] is False
    assert not set(CtSettings.model_fields) & set(saved), (
        "turning the CT off clears its settings"
    )


def test_two_failures_rebuild_two_more_reset(firmware, live_api):
    network = sys.modules["network"]
    machine = sys.modules["machine"]
    net = firmware["net"]
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    rebuilds_at_boot = network.rebuilds
    live_api.api.behavior = Behavior(Mode=ApiMode.NotFound)

    tick_heartbeat(firmware, meter)
    assert meter.link.failures == 1 and network.rebuilds == rebuilds_at_boot
    tick_heartbeat(firmware, meter)
    assert meter.link.failures == 2 and network.rebuilds == rebuilds_at_boot + 1, (
        "the second failure rebuilds the link"
    )
    assert meter.link.is_up()
    tick_heartbeat(firmware, meter)
    assert meter.link.failures == 3
    with pytest.raises(machine.ResetRequestedError):
        tick_heartbeat(firmware, meter)
    assert machine.mem32[net.watchdog_scratch_addr(0)] == net.SELF_RESET_MARKER
    assert machine.mem32[net.watchdog_scratch_addr(1)] == 1


def test_a_timed_out_post_is_a_failure_and_costs_the_bound(firmware, live_api):
    utime = sys.modules["utime"]
    net = firmware["net"]
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    live_api.api.behavior = Behavior(Mode=ApiMode.Slow, SlowS=net.POST_TIMEOUT_S * 0.2)
    before = utime.time()
    meter.heartbeat.post()
    assert meter.link.failures == 1
    assert utime.time() - before == net.POST_TIMEOUT_S


def test_a_dropped_connection_is_a_failure(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    live_api.api.behavior = Behavior(Mode=ApiMode.Drop)
    meter.heartbeat.post()
    assert meter.link.failures == 1


def test_after_a_self_reset_the_next_one_waits_for_the_budget(firmware, live_api):
    machine = sys.modules["machine"]
    utime = sys.modules["utime"]
    net = firmware["net"]
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    live_api.api.behavior = Behavior(Mode=ApiMode.NotFound)
    with pytest.raises(machine.ResetRequestedError):
        for _ in range(4):
            tick_heartbeat(firmware, meter)

    mods = reboot(firmware)
    meter = mods["async_btu_main"].AsyncBtuMeter()
    assert meter.reset_cause == "SelfReset"
    assert meter.link.self_reset_count == 1
    assert meter.link.reset_budget_s() == net.SELF_RESET_BUDGET_S
    meter.boot()
    beat = live_api.api.posts("pico.heartbeat")[-1]
    assert beat.payload["ResetCause"] == "SelfReset"
    for _ in range(4):
        tick_heartbeat(firmware, meter)
    assert meter.link.wants_reset(), "the chain ran"
    assert meter.heartbeat.uptime_s() < net.SELF_RESET_BUDGET_S
    utime.advance(net.SELF_RESET_BUDGET_S)
    with pytest.raises(machine.ResetRequestedError):
        tick_heartbeat(firmware, meter)
    assert machine.mem32[net.watchdog_scratch_addr(1)] == 2

    mods = reboot(firmware)
    meter = mods["async_btu_main"].AsyncBtuMeter()
    assert meter.link.reset_budget_s() == 2 * net.SELF_RESET_BUDGET_S


def test_budget_is_capped():
    sys.modules.pop("net", None)
    import net

    assert (
        net.Link("wifi", self_reset_count=10).reset_budget_s()
        == net.SELF_RESET_BUDGET_MAX_S
    )


def test_the_first_200_clears_the_self_reset_count(firmware, live_api):
    machine = sys.modules["machine"]
    net = firmware["net"]
    machine.mem32[net.watchdog_scratch_addr(0)] = net.SELF_RESET_MARKER
    machine.mem32[net.watchdog_scratch_addr(1)] = 3
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    assert meter.link.self_reset_count == 3
    assert machine.mem32[net.watchdog_scratch_addr(0)] == 0, (
        "the marker is cleared as soon as it is read"
    )
    meter.boot()
    assert meter.link.self_reset_count == 0
    assert machine.mem32[net.watchdog_scratch_addr(1)] == 0


def test_a_watchdog_boot_without_the_marker_says_watchdog(firmware):
    machine = sys.modules["machine"]
    machine.set_reset_cause(machine.WDT_RESET)
    try:
        meter = firmware["async_btu_main"].AsyncBtuMeter()
        assert meter.reset_cause == "Watchdog"
    finally:
        machine.set_reset_cause(machine.PWRON_RESET)


def test_tank_module_sync_timer_starts_on_the_offset(firmware, live_api):
    live_api.api.behavior = Behavior(ParamsOverrides={"tank": {"CapturePeriodS": 300}})
    tank = firmware["tank_module_3_main"].TankModule3()
    tank.boot()
    params = live_api.api.posts("tank.module.params")[0]
    assert params.refused is None and params.version == "210"
    assert params.payload["MacAddress"] == "28:cd:c1:0f:3a:20"
    offset_ms = round(tank.capture_offset_seconds * 1000)
    assert 0 < offset_ms <= 300_000
    assert tank.sync_report_timer.period == offset_ms
    tank.sync_report_timer.fire()
    tank.loop_once()
    assert tank.sync_report_timer.period == 300_000
    assert live_api.api.posts("microvolts")[-1].refused is None


def test_a_failed_data_post_waits_for_the_next_heartbeat(firmware, live_api):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    live_api.api.behavior = Behavior(Mode=ApiMode.NotFound)
    meter.gpm = 1.0
    meter.pending_async_check = True
    meter.loop_once()
    snapshots = len(live_api.api.posts("multichannel.snapshot"))
    for _ in range(5):
        meter.pending_async_check = True
        meter.loop_once()
    assert len(live_api.api.posts("multichannel.snapshot")) == snapshots, (
        "no retry before a heartbeat"
    )
    assert meter.link.failures == 1
    live_api.api.behavior = Behavior()
    tick_heartbeat(firmware, meter)
    meter.pending_async_check = True
    meter.loop_once()
    assert len(live_api.api.posts("multichannel.snapshot")) == snapshots + 1
    assert meter.last_sent_gpm == 1.0


def test_tank_module_holds_data_posts_after_a_failure(firmware, live_api):
    tank = firmware["tank_module_3_main"].TankModule3()
    tank.boot()
    live_api.api.behavior = Behavior(Mode=ApiMode.NotFound)
    tank.sync_flag = True
    tank.loop_once()
    posted = len(live_api.api.posts("microvolts"))
    tank.sync_flag = True
    tank.loop_once()
    assert len(live_api.api.posts("microvolts")) == posted
    live_api.api.behavior = Behavior()
    tick_heartbeat(firmware, tank)
    tank.loop_once()
    assert len(live_api.api.posts("microvolts")) == posted + 1


def test_every_wifi_connect_starts_from_inactive(firmware):
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.link.connect()
    assert meter.link.nic.is_active and meter.link.is_up()
    assert meter.link.nic.deactivations == 0, (
        "a fresh chip was never active, nothing to deactivate"
    )
    meter.link.nic.connected = False
    meter.link.connect()
    assert meter.link.nic.deactivations == 1, (
        "a reconnect on a live chip cycles active(False) first"
    )


def test_a_timed_out_association_is_tried_again_from_inactive(firmware):
    network = sys.modules["network"]
    network.fail_next_associations(1)
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.link.connect()
    assert meter.link.is_up()
    assert meter.link.nic.deactivations == 1, (
        "the second attempt starts from active(False)"
    )


def test_connect_gives_up_after_the_attempts(firmware):
    network = sys.modules["network"]
    net = firmware["net"]
    network.fail_next_associations(net.CONNECT_ATTEMPTS)
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    before = sys.modules["utime"].time()
    with pytest.raises(RuntimeError):
        meter.link.connect()
    assert not meter.link.is_up()
    elapsed = sys.modules["utime"].time() - before
    assert elapsed >= net.CONNECT_ATTEMPTS * net.CONNECT_TIMEOUT_S, (
        "every attempt waits out its own timeout"
    )
    network.fail_next_associations(0)


def test_an_ethernet_rebuild_deactivates_the_chip_first(firmware, live_api, pico_fs):
    comms = json.loads((pico_fs / "comms_config.json").read_text())
    comms = {
        "WifiOrEthernet": "ethernet",
        "BaseUrl": comms["BaseUrl"],
        "PicoBoardVariant": "PicoWiznetEth2040",
    }
    (pico_fs / "comms_config.json").write_text(json.dumps(comms))
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    first_nic = meter.link.nic
    live_api.api.behavior = Behavior(Mode=ApiMode.NotFound)
    tick_heartbeat(firmware, meter)
    tick_heartbeat(firmware, meter)
    assert meter.link.rebuilt
    assert first_nic.deactivations == 1, (
        "the old chip object is deactivated before the re-init"
    )
    assert meter.link.nic is not first_nic and meter.link.is_up()


def test_params_retry_right_after_a_rebuild(firmware, live_api):
    network = sys.modules["network"]
    network.set_associates(False)
    try:
        meter = firmware["async_btu_main"].AsyncBtuMeter()
        meter.boot()
        assert not meter.params_answered
        assert meter.link.failures == 3, (
            "heartbeat, code-update and params all failed with no link"
        )
        network.set_associates(True)
        meter.loop_once()
        assert meter.link.rebuilds == 1 and meter.link.is_up()
        meter.loop_once()
        assert meter.params_answered, (
            "the params post went as soon as the link was back"
        )
        assert live_api.api.posts("async.btu.params")[-1].refused is None
    finally:
        network.set_associates(True)
