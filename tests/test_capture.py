"""The BTU meter's once-a-second measurement over its capture rings. A
test writes what the ADC and the hall PIO would have written into the
rings, moves the DMA write address to say how far the hardware got, and
fires the measure timer; the viper reductions run as plain Python."""

import json
import math
import sys

import pytest

FLOW_CONFIG = {
    "ReadFlow": True,
    "FlowChannelName": "primary-flow",
    "SendHz": False,
    "GallonsPerPulse": 0.0009,
    "AsyncCaptureDeltaGpmX100": 10,
}
CT_CONFIG = {
    "ReadCt": True,
    "CtFundamentalChannelName": "primary-pump-fundamental",
    "CtPlainChannelName": "primary-pump-plain",
    "CtDeviceType": "YhdcSct013100",
    "MainsHz": 60,
    "CtRatio": 2000,
    "CtPrimaryTurns": 1,
    "CtBurdenOhms": 470,
    "CtGainX1000": 1000,
    "AsyncCaptureDeltaCtMicroAmps": 20000,
}
TEMPS_CONFIG = {
    "ReadTemps": True,
    "HotChannelName": "hp-lwt",
    "ColdChannelName": "hp-ewt",
    "ThermistorBeta": 3977,
    "AsyncCaptureDeltaCelsiusX100": 20,
}


def counts_for_celsius(btu, celsius):
    """The 12-bit code the thermistor divider gives at a temperature."""
    r_kohms = btu.THERMISTOR_R0_KOHMS * math.exp(
        btu.DEFAULT_THERMISTOR_BETA * (1 / (celsius + 273) - 1 / btu.THERMISTOR_T0)
    )
    volts = btu.ADC_REF_V * r_kohms / (r_kohms + btu.R_FIXED_KOHMS)
    return round(volts / btu.ADC_VOLTS_PER_COUNT)


def started_meter(firmware, pico_fs, config):
    """A meter with a flow meter plus whatever `config` turns on."""
    (pico_fs / "app_config.json").write_text(json.dumps({**FLOW_CONFIG, **config}))
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.start_capture()
    return meter


def fill_adc(meter, seconds, sample):
    """Write `seconds` more of round-robin samples: the k-th sample the ADC
    converts since arming is at frame position k mod channels (the ADC
    converts AINSEL, the first channel, first), and `sample(position,
    frame)` gives its code. Lowers the DMA's remaining count by the samples
    written."""
    btu = sys.modules["async_btu_main"]
    nch = len(meter.adc.channels)
    ring = meter.adc.ring.cast("H")
    written = btu.DMA_COUNT - meter.adc.dma.count
    total = seconds * btu.ADC_SAMPLES_PER_CHANNEL_S * nch
    for k in range(written, written + total):
        position = k % nch
        frame = k // nch
        ring[k & meter.adc.mask] = sample(position, frame)
    meter.adc.dma.count -= total


def ct_sample(amplitude_counts, harmonics=()):
    """A CT waveform on the mid-rail bias: a 60 Hz fundamental of the
    given amplitude plus (order, amplitude) harmonics."""

    def code(frame):
        t = frame / 900
        value = amplitude_counts * math.sin(2 * math.pi * 60 * t)
        for order, amplitude in harmonics:
            value += amplitude * math.sin(2 * math.pi * 60 * order * t)
        return 2048 + round(value)

    return code


def amps_for_counts(btu, rms_counts):
    return rms_counts * btu.ADC_VOLTS_PER_COUNT * 2000 / 470


def test_a_block_sum_of_squares_is_a_small_int(firmware):
    """The viper CT sums return through an int32 array into Python; under
    2^30 they stay small ints, never a heap-allocated big int."""
    btu = firmware["async_btu_main"]
    assert btu.ADC_BLOCK_FRAMES * btu.ADC_MID_COUNTS**2 < 2**30


def test_temperatures_and_ct_from_one_second(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {**TEMPS_CONFIG, **CT_CONFIG})
    hot, cold = counts_for_celsius(btu, 45.0), counts_for_celsius(btu, 21.0)
    ct = ct_sample(300)
    fill_adc(meter, 1, lambda position, frame: (hot, cold, ct(frame))[position])

    meter.measure(None)

    assert meter.hot == pytest.approx(45.0, abs=0.1)
    assert meter.cold == pytest.approx(21.0, abs=0.1)
    expected = amps_for_counts(btu, 300 / math.sqrt(2))
    assert meter.ct_fundamental_amps == pytest.approx(expected, rel=0.01)
    assert meter.ct_plain_amps == pytest.approx(expected, rel=0.01)


def test_plain_rms_carries_the_harmonics_and_the_fundamental_does_not(
    firmware, pico_fs
):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, CT_CONFIG)
    ct = ct_sample(300, harmonics=[(3, 150), (5, 90)])
    fill_adc(meter, 1, lambda position, frame: ct(frame))

    meter.measure(None)

    assert meter.ct_fundamental_amps == pytest.approx(
        amps_for_counts(btu, 300 / math.sqrt(2)), rel=0.01
    )
    assert meter.ct_plain_amps == pytest.approx(
        amps_for_counts(btu, math.sqrt(300**2 + 150**2 + 90**2) / math.sqrt(2)),
        rel=0.01,
    )


def test_a_ct_mean_off_the_bias_is_no_reading(firmware, pico_fs):
    meter = started_meter(firmware, pico_fs, CT_CONFIG)
    fill_adc(meter, 1, lambda position, frame: 0)

    meter.measure(None)

    assert meter.ct_fundamental_amps is None and meter.ct_plain_amps is None


def test_an_open_thermistor_is_a_fault_not_a_temperature(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, TEMPS_CONFIG)
    cold = counts_for_celsius(btu, 21.0)
    fill_adc(meter, 1, lambda position, frame: (4095, cold)[position])

    meter.measure(None)

    assert meter.hot is None
    assert meter.cold == pytest.approx(21.0, abs=0.1)


def test_a_flow_only_meter_starts_no_adc(firmware, pico_fs):
    meter = started_meter(firmware, pico_fs, {})
    assert meter.adc is None
    meter.measure(None)
    assert meter.hot is None and meter.ct_fundamental_amps is None


def write_edges(meter, stamps):
    """Append PIO timestamps (the timebase counts down) to the hall ring and
    lower the DMA's remaining count by as many."""
    btu = sys.modules["async_btu_main"]
    ring = meter.hall.ring.cast("I")
    written = btu.DMA_COUNT - meter.hall.dma.count
    for i, stamp in enumerate(stamps):
        ring[(written + i) & meter.hall.mask] = stamp & 0xFFFFFFFF
    meter.hall.dma.count -= len(stamps)


def test_flow_from_the_edge_intervals(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [0xF000_0000 - 20_000 * i for i in range(51)])

    meter.measure(None)

    hz = 1_000_000 / (20_000 + btu.HALL_SLIP_US)
    assert meter.hz == pytest.approx(hz)
    assert meter.gpm == pytest.approx(hz * btu.DEFAULT_GALLONS_PER_PULSE * 60)


def test_intervals_span_the_timebase_wrap(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [30_000 - 10_000 * i for i in range(10)])

    meter.measure(None)

    assert meter.hz == pytest.approx(1_000_000 / (10_000 + btu.HALL_SLIP_US))


def test_a_stopping_flow_sinks_to_zero(firmware, pico_fs):
    utime = sys.modules["utime"]
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [0xF000_0000 - 200_000 * i for i in range(6)])
    meter.measure(None)
    assert meter.hz == pytest.approx(5.0, rel=0.001)

    utime.advance(4)
    meter.measure(None)
    assert meter.hz == pytest.approx(0.25, rel=0.01), "at most one pulse in 4 s"

    utime.advance(60)
    meter.measure(None)
    assert meter.gpm == 0.0 and meter.hz == 0.0


def test_a_late_tick_keeps_the_channels_in_order(firmware, pico_fs):
    """Two seconds unread at three channels is more than the ring holds:
    the second is skipped, and the next second's channels are still in
    their places."""
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {**TEMPS_CONFIG, **CT_CONFIG})
    hot, cold = counts_for_celsius(btu, 45.0), counts_for_celsius(btu, 21.0)
    ct = ct_sample(300)
    fill_adc(meter, 1, lambda position, frame: (hot, cold, ct(frame))[position])
    meter.measure(None)
    fill_adc(meter, 2, lambda position, frame: (hot, cold, ct(frame))[position])

    meter.measure(None)

    assert meter.adc.overruns == 1
    assert meter.hot is None and meter.ct_fundamental_amps is None, (
        "a second with no blocks is no reading, not last second's"
    )
    fill_adc(meter, 1, lambda position, frame: (hot, cold, ct(frame))[position])
    meter.measure(None)
    assert meter.hot == pytest.approx(45.0, abs=0.1)
    assert meter.cold == pytest.approx(21.0, abs=0.1)
    assert meter.ct_fundamental_amps is not None


def test_temps_only_reads_two_channels(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, TEMPS_CONFIG)
    assert meter.adc.channels == [btu.HOT_ADC, btu.COLD_ADC]
    hot, cold = counts_for_celsius(btu, 60.0), counts_for_celsius(btu, 30.0)
    fill_adc(meter, 1, lambda position, frame: (hot, cold)[position])

    meter.measure(None)

    assert meter.hot == pytest.approx(60.0, abs=0.1)
    assert meter.cold == pytest.approx(30.0, abs=0.1)


def test_a_spent_adc_dma_is_rearmed(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, CT_CONFIG)
    meter.adc.dma.count = btu.DMA_REARM_BELOW - 1

    meter.measure(None)

    assert meter.adc.dma.count == btu.DMA_COUNT and meter.adc.dma.running
    fill_adc(meter, 1, lambda position, frame: ct_sample(300)(frame))
    meter.measure(None)
    assert meter.ct_fundamental_amps is not None


def test_a_spent_hall_dma_is_rearmed_and_pairs_on(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [0xF000_0000 - 20_000 * i for i in range(10)])
    meter.measure(None)
    meter.hall.dma.count = btu.DMA_REARM_BELOW - 1

    meter.measure(None)

    assert meter.hall.dma.count == btu.DMA_COUNT and meter.hall.dma.running
    write_edges(meter, [0xF000_0000 - 20_000 * i for i in range(10, 20)])
    meter.measure(None)
    assert meter.hz == pytest.approx(1_000_000 / (20_000 + btu.HALL_SLIP_US))


def test_a_lapped_hall_ring_reads_the_newest_stamps(firmware, pico_fs):
    btu = firmware["async_btu_main"]
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [0xF000_0000 - 50_000 * i for i in range(5)])
    meter.measure(None)
    write_edges(meter, [0xE000_0000 - 5_000 * i for i in range(600)])

    meter.measure(None)

    assert meter.hz == pytest.approx(1_000_000 / (5_000 + btu.HALL_SLIP_US))


def test_a_first_edge_after_a_stop_is_no_rate_yet(firmware, pico_fs):
    meter = started_meter(firmware, pico_fs, {})
    write_edges(meter, [0xF000_0000])

    meter.measure(None)

    assert meter.hz == 0.0 and meter.gpm == 0.0
    write_edges(meter, [0xF000_0000 - 100_000])
    meter.measure(None)
    assert meter.hz == pytest.approx(10.0, rel=0.001)


def test_the_adc_is_idle_before_its_fifo_is_drained(firmware, pico_fs):
    """A conversion in flight when start() stops a free-running ADC (left
    running by the previous firmware across a soft reset) lands after the
    drain and shifts every frame by one channel. start() waits for READY,
    so the drain takes that sample too."""
    btu = firmware["async_btu_main"]
    mem32 = sys.modules["machine"].mem32
    mem32.reads.clear()

    started_meter(firmware, pico_fs, {**TEMPS_CONFIG, **CT_CONFIG})

    reads = [a for a in mem32.reads if a in (btu.ADC_CS, btu.ADC_FCS)]
    assert reads and reads[0] == btu.ADC_CS, "READY is polled before the drain"


def test_a_ct_change_past_the_delta_posts_at_once(firmware, pico_fs, live_api):
    """Switching a 0.1 A load off is past the 20 mA delta: the next report
    posts both CT channels without waiting for the sync."""
    (pico_fs / "app_config.json").write_text(json.dumps({**FLOW_CONFIG, **CT_CONFIG}))
    meter = firmware["async_btu_main"].AsyncBtuMeter()
    meter.boot()
    meter.last_sync_report_s = sys.modules["utime"].time()
    meter.ct_fundamental_amps, meter.ct_plain_amps = 0.107, 0.109
    meter.report()
    posted = len(live_api.api.posts("multichannel.snapshot"))

    meter.ct_fundamental_amps, meter.ct_plain_amps = 0.007, 0.020
    meter.report()

    snapshots = live_api.api.posts("multichannel.snapshot")
    assert len(snapshots) == posted + 1
    last = snapshots[-1].payload
    assert last["ChannelNameList"][-2:] == [
        "primary-pump-fundamental",
        "primary-pump-plain",
    ]
    assert last["MeasurementList"][-2:] == [7000, 20000]
    assert last["UnitList"][-2:] == ["CurrentRmsMicroAmps", "CurrentRmsMicroAmps"]
