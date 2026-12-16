"""Bench probe: hall flow, thermistors and CT captured in hardware.

Runs standalone on a Pico (RP2040 or RP2350) on a Gw101, no network.

- Hall (GP22): a PIO state machine timestamps each falling edge that
  stays low for MIN_WIDTH_US, on a free-running 1 us count-down
  timebase, and a DMA channel copies the timestamps into a ring.
- ADC: free-running round-robin over AIN0 (hot), AIN1 (cold) and
  AIN2 (CT) at SPS_PER_CHANNEL each, copied by DMA into a ring.
- Once a second the main loop reduces both rings with viper code in
  blocks of BLOCK_CYCLES whole mains cycles and prints one line:
  temperatures (block means), CT fundamental and plain RMS in amps,
  flow, the reduction time and free heap.

Edit the constants below for the bench. Stop with Ctrl-C; the ADC,
DMA and state machine are released so the script can be re-run.
"""

import gc
import math
import os
import time
from array import array

import machine
import micropython
import rp2
import uctypes

# ---- bench configuration ----------------------------------------------
MAINS_HZ = 50
SPS_PER_CHANNEL = 900  # a multiple of 300: whole cycles at 50 and 60 Hz
BLOCK_CYCLES = 10

CT_RATIO = 2000  # 100 A : 50 mA
CT_PRIMARY_TURNS = 1
CT_BURDEN_OHMS = 470  # Gw101 RevD R5
CT_GAIN_X1000 = 1000

GALLONS_PER_PULSE = 0.0009
MIN_WIDTH_US = 300
ZERO_FLOW_GPM = 0.01
MAX_GAP_US = 60_000_000

THERMISTOR_BETA = 3977
R_FIXED_KOHMS = 5.6
THERMISTOR_R0_KOHMS = 10
THERMISTOR_T0 = 298
RAIL_MARGIN_V = 0.05
MIN_PLAUSIBLE_C = -30
MAX_PLAUSIBLE_C = 130

HALL_PIN = 22
# Optional pulse source for testing without a hall sensor: a hardware
# PWM square wave on a spare pin, jumpered to J5 signal (GP0 is Pico pin
# 1, unconnected on the Gw101). None for no test pulses. machine.PWM
# reaches down to about 8 Hz on an RP2040.
TEST_PULSE_PIN = 0
TEST_PULSE_HZ = 78
HALL_SM_ID = 0  # PIO0 SM0; the Pico W's CYW43 driver prefers PIO1
# Loop iterations the PIO spends per confirmed pulse without counting
# the timebase (estimate; the bench checks it against a known rate).
SLIP_US = 4

# ---- chip registers ----------------------------------------------------
IS_RP2350 = "RP2350" in os.uname().machine
ADC_BASE = 0x400A0000 if IS_RP2350 else 0x4004C000
DREQ_ADC = 48 if IS_RP2350 else 36
ADC_CS = ADC_BASE + 0x00
ADC_FCS = ADC_BASE + 0x08
ADC_FIFO = ADC_BASE + 0x0C
ADC_DIV = ADC_BASE + 0x10
CS_EN = 1 << 0
CS_START_MANY = 1 << 3
FCS_EN = 1 << 0
FCS_DREQ_EN = 1 << 3
FCS_EMPTY = 1 << 8
FCS_UNDER_OVER = (1 << 10) | (1 << 11)
ADC_CLOCK_HZ = 48_000_000

DMA_BASE = 0x50000000
DMA_CH_STRIDE = 0x40
DMA_WRITE_ADDR = 0x04
DMA_TRANS_COUNT = 0x08
DMA_COUNT = 0x3FFFFFFF  # small int; about 4.6 days at 2700 per second

PIO_BASES = (0x50200000, 0x50300000, 0x50400000)
PIO_RXF0 = 0x20

CHANNELS = (0, 1, 2)  # hot, cold, CT: frame offsets 0, 1, 2
# Which channel the first captured sample comes from, as a position in
# CHANNELS. The round-robin converts AINSEL first; the V0 V1 V2 columns
# check it (open thermistor ~3.3 V, CT bias ~1.65 V).
FIRST_SAMPLE_POSITION = 0
HOT, COLD, CT = 0, 1, 2
ADC_RING_BYTES = 8192  # 4096 samples, about 1.5 s at 2700 per second
HALL_RING_BYTES = 2048  # 512 edges

VOLTS_PER_COUNT = 3.3 / 4095
AMPS_PER_VOLT = CT_RATIO / (CT_BURDEN_OHMS * CT_PRIMARY_TURNS) * CT_GAIN_X1000 / 1000


def aligned(nbytes):
    """A buffer and the address inside it aligned to nbytes, as the DMA
    ring mode requires. The buffer must stay referenced."""
    raw = bytearray(2 * nbytes)
    addr = uctypes.addressof(raw)
    return raw, addr + ((-addr) & (nbytes - 1))


@rp2.asm_pio()
def hall_timestamps():
    # OSR holds the minimum width in loop iterations; X is the timebase.
    # Every waiting loop takes three cycles and decrements X once, so at
    # 3 MHz X counts down once a microsecond.
    pull(block)
    mov(x, invert(null))
    # Re-arm: the pin must stay high for the minimum width.
    label("hi_start")
    mov(y, osr)
    label("hi")
    jmp(pin, "hi_y")
    jmp(x_dec, "hi_start")
    jmp("hi_start")
    label("hi_y")
    jmp(y_dec, "hi_x")
    jmp("wl")
    label("hi_x")
    jmp(x_dec, "hi")
    jmp("hi")
    # Armed: wait for the pin to go low.
    label("wl")
    jmp(pin, "wl_h")
    jmp("lo_start")
    label("wl_h")
    jmp(x_dec, "wl")[1]
    jmp("wl")
    # The pin must stay low for the minimum width; a bounce re-arms.
    label("lo_start")
    mov(y, osr)
    label("lo")
    jmp(pin, "wl")
    jmp(y_dec, "lo_x")
    mov(isr, x)
    push(noblock)
    jmp("hi_start")
    label("lo_x")
    jmp(x_dec, "lo")
    jmp("lo")


@micropython.viper
def reduce_adc_block(ring: int, tab, out, p):
    """One block of whole cycles. p: read index, frames, ring mask,
    channels per frame, samples per cycle. out: hot sum, cold sum,
    CT sum, CT sum of squares, CT cos sum, CT sin sum, all centred
    CT sums on x - 2048."""
    b = ptr16(ring)
    t = ptr32(tab)
    o = ptr32(out)
    q = ptr32(p)
    rd = q[0]
    frames = q[1]
    mask = q[2]
    nch = q[3]
    spc = q[4]
    sh = 0
    sc = 0
    s = 0
    s2 = 0
    sci = 0
    ssi = 0
    ph = 0
    k = 0
    while k < frames:
        sh += int(b[rd & mask])
        sc += int(b[(rd + 1) & mask])
        d = int(b[(rd + 2) & mask]) - 2048
        s += d
        s2 += d * d
        sci += d * t[ph]
        ssi += d * t[spc + ph]
        ph += 1
        if ph == spc:
            ph = 0
        rd += nch
        k += 1
    o[0] = sh
    o[1] = sc
    o[2] = s
    o[3] = s2
    o[4] = sci
    o[5] = ssi


@micropython.viper
def reduce_hall(ring: int, out, p):
    """New edges since the last call. p: read index, new edges, ring
    mask, last timestamp (state), have-last flag (state), slip, max
    gap. out: intervals counted, their total in us, the newest interval
    in us."""
    b = ptr32(ring)
    o = ptr32(out)
    q = ptr32(p)
    rd = q[0]
    n = q[1]
    mask = q[2]
    last = uint(q[3])
    have = q[4]
    slip = q[5]
    maxg = uint(q[6])
    cnt = 0
    span = 0
    gap = 0
    k = 0
    while k < n:
        ts = uint(b[(rd + k) & mask])
        if have:
            g = last - ts
            if g <= maxg:
                gap = int(g) + slip
                span += gap
                cnt += 1
        last = ts
        have = 1
        k += 1
    q[3] = int(last)
    q[4] = have
    o[0] = cnt
    o[1] = span
    o[2] = gap


def celsius(volts):
    """Beta-formula temperature, or None when the read is a fault: within
    RAIL_MARGIN_V of either rail, or outside the plausible range."""
    if volts <= RAIL_MARGIN_V or volts >= 3.3 - RAIL_MARGIN_V:
        return None
    r_therm = 1 / ((3.3 / volts - 1) / R_FIXED_KOHMS)
    c = 1 / ((1 / THERMISTOR_T0) + (math.log(r_therm / THERMISTOR_R0_KOHMS) / THERMISTOR_BETA)) - 273
    if c < MIN_PLAUSIBLE_C or c > MAX_PLAUSIBLE_C:
        return None
    return c


def idle_spin_calibration():
    """Spins of the idle loop in one second with nothing else running:
    the 100% figure the per-tick spin count is divided by."""
    gc.collect()
    end_ms = time.ticks_add(time.ticks_ms(), 1000)
    spins = 0
    while time.ticks_diff(end_ms, time.ticks_ms()) > 0:
        spins += 1
    return spins


def fmt_c(c):
    return "FAULT" if c is None else "{:6.2f}".format(c)


def main():
    assert SPS_PER_CHANNEL % MAINS_HZ == 0
    spc = SPS_PER_CHANNEL // MAINS_HZ
    nch = len(CHANNELS)
    frames_per_block = spc * BLOCK_CYCLES
    samples_per_block = frames_per_block * nch
    adc_mask = ADC_RING_BYTES // 2 - 1
    hall_mask = HALL_RING_BYTES // 4 - 1

    tab = array("i", [round(1024 * math.cos(2 * math.pi * i / spc)) for i in range(spc)]
                + [round(1024 * math.sin(2 * math.pi * i / spc)) for i in range(spc)])
    adc_out = array("i", [0] * 6)
    adc_p = array("i", [0, frames_per_block, adc_mask, nch, spc])
    hall_out = array("i", [0] * 3)
    hall_p = array("i", [0, 0, hall_mask, 0, 0, SLIP_US, MAX_GAP_US])

    adc_raw, adc_ring = aligned(ADC_RING_BYTES)
    hall_raw, hall_ring = aligned(HALL_RING_BYTES)

    # machine.ADC puts each pad in analog mode; conversions are ours after.
    for pin in (26, 27, 28):
        machine.ADC(pin)

    test_pwm = None
    if TEST_PULSE_PIN is not None:
        test_pwm = machine.PWM(machine.Pin(TEST_PULSE_PIN), freq=TEST_PULSE_HZ, duty_u16=32768)
        print("test pulses: {} Hz on GP{}".format(test_pwm.freq(), TEST_PULSE_PIN))

    # ---- hall: PIO timestamps -> DMA ring
    hall_pin = machine.Pin(HALL_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
    sm = rp2.StateMachine(HALL_SM_ID, hall_timestamps, freq=3_000_000, jmp_pin=hall_pin)
    pio_idx, sm_idx = HALL_SM_ID // 4, HALL_SM_ID % 4
    hall_dma = rp2.DMA()
    hall_dma.config(
        read=PIO_BASES[pio_idx] + PIO_RXF0 + 4 * sm_idx,
        write=hall_ring,
        count=DMA_COUNT,
        ctrl=hall_dma.pack_ctrl(size=2, inc_read=False, inc_write=True, ring_size=11, ring_sel=True,
                                treq_sel=pio_idx * 8 + 4 + sm_idx),
        trigger=True,
    )
    sm.put(MIN_WIDTH_US)
    sm.active(1)

    # ---- ADC: round-robin free-running -> DMA ring
    machine.mem32[ADC_CS] = CS_EN
    for _ in range(100):  # let a conversion in flight finish before the drain
        if machine.mem32[ADC_CS] & (1 << 8):
            break
    machine.mem32[ADC_FCS] = FCS_EN | FCS_UNDER_OVER
    while not machine.mem32[ADC_FCS] & FCS_EMPTY:
        machine.mem32[ADC_FIFO]
    machine.mem32[ADC_DIV] = (ADC_CLOCK_HZ * 256) // (SPS_PER_CHANNEL * nch) - 256
    machine.mem32[ADC_FCS] = (1 << 24) | FCS_DREQ_EN | FCS_EN
    adc_dma = rp2.DMA()
    adc_dma.config(
        read=ADC_FIFO,
        write=adc_ring,
        count=DMA_COUNT,
        ctrl=adc_dma.pack_ctrl(size=1, inc_read=False, inc_write=True, ring_size=13, ring_sel=True,
                               treq_sel=DREQ_ADC),
        trigger=True,
    )
    rrobin = 0
    for ch in CHANNELS:
        rrobin |= 1 << ch
    machine.mem32[ADC_CS] = (rrobin << 16) | (CHANNELS[0] << 12) | CS_START_MANY | CS_EN

    adc_wa = DMA_BASE + DMA_CH_STRIDE * adc_dma.channel + DMA_WRITE_ADDR
    hall_wa = DMA_BASE + DMA_CH_STRIDE * hall_dma.channel + DMA_WRITE_ADDR
    adc_tc = DMA_BASE + DMA_CH_STRIDE * adc_dma.channel + DMA_TRANS_COUNT
    # Start reading at the first sample from CHANNELS[0]; the samples
    # before it are skipped so every frame is hot, cold, CT.
    adc_rd = (nch - FIRST_SAMPLE_POSITION) % nch
    adc_last = 0
    adc_avail = -adc_rd
    hall_rd = 0
    hall_last = 0
    overruns = 0
    last_rate_hz = 0.0
    last_edge_ms = None

    print("chip {} mains {} Hz, {} per channel, {} samples a cycle; CT {}:1 x{} turns on {} ohm".format(
        "RP2350" if IS_RP2350 else "RP2040", MAINS_HZ, SPS_PER_CHANNEL, spc, CT_RATIO, CT_PRIMARY_TURNS,
        CT_BURDEN_OHMS))
    print("t_s  hot_C  cold_C  ct_fund_A  ct_plain_A  plain/fund  gpm  hz  edges  blocks  reduce_us  idle_%  free  overruns  V0 V1 V2")

    idle_full = idle_spin_calibration()
    start_ms = time.ticks_ms()
    next_ms = time.ticks_add(start_ms, 1000)
    try:
        while True:
            # Spin, not sleep, until the next tick: the spin count against
            # the calibration is the share of the second the CPU had free.
            spins = 0
            while time.ticks_diff(next_ms, time.ticks_ms()) > 0:
                spins += 1
            idle_pct = 100 * spins / idle_full
            next_ms = time.ticks_add(next_ms, 1000)
            t0 = time.ticks_us()

            # ADC progress since the last tick
            pos = ((machine.mem32[adc_wa] - adc_ring) >> 1) & adc_mask
            adc_avail += (pos - adc_last) & adc_mask
            adc_last = pos
            if adc_avail > adc_mask + 1 - samples_per_block:
                overruns += 1
                skip = (adc_avail // nch) * nch
                adc_rd = (adc_rd + skip) & adc_mask
                adc_avail -= skip
            blocks = 0
            hot = cold = ct_sum = 0
            fund_sq = plain_sq = 0.0
            while adc_avail >= samples_per_block:
                adc_p[0] = adc_rd
                reduce_adc_block(adc_ring, tab, adc_out, adc_p)
                hot += adc_out[0]
                ct_sum += adc_out[2]
                cold += adc_out[1]
                n = frames_per_block
                mean = adc_out[2] / n
                plain_sq += max(adc_out[3] / n - mean * mean, 0.0)
                amp = 2 * math.sqrt(adc_out[4] * adc_out[4] + adc_out[5] * adc_out[5]) / (n * 1024)
                fund_sq += amp * amp / 2
                adc_rd = (adc_rd + samples_per_block) & adc_mask
                adc_avail -= samples_per_block
                blocks += 1

            # Hall progress since the last tick
            hpos = ((machine.mem32[hall_wa] - hall_ring) >> 2) & hall_mask
            new_edges = (hpos - hall_last) & hall_mask
            hall_last = hpos
            hall_p[0] = hall_rd
            hall_p[1] = new_edges
            reduce_hall(hall_ring, hall_out, hall_p)
            hall_rd = hpos
            now_ms = time.ticks_ms()
            if hall_out[0] > 0:
                hz = hall_out[0] * 1_000_000 / hall_out[1]
                last_rate_hz = 1_000_000 / hall_out[2]
                last_edge_ms = now_ms
            elif new_edges and last_edge_ms is None:
                hz = 0.0
                last_edge_ms = now_ms
            elif last_edge_ms is not None:
                # No interval this tick: the rate is at most one pulse
                # over the time since the last edge (seen to within a tick).
                age_s = time.ticks_diff(now_ms, last_edge_ms) / 1000
                hz = min(last_rate_hz, 1 / age_s) if age_s > 0 else last_rate_hz
            else:
                hz = 0.0
            gpm = hz * GALLONS_PER_PULSE * 60
            if gpm < ZERO_FLOW_GPM:
                gpm = 0.0

            reduce_us = time.ticks_diff(time.ticks_us(), t0)
            if blocks:
                n_all = blocks * frames_per_block
                hot_c = celsius(hot / n_all * VOLTS_PER_COUNT)
                cold_c = celsius(cold / n_all * VOLTS_PER_COUNT)
                fund_a = math.sqrt(fund_sq / blocks) * VOLTS_PER_COUNT * AMPS_PER_VOLT
                plain_a = math.sqrt(plain_sq / blocks) * VOLTS_PER_COUNT * AMPS_PER_VOLT
                ratio = plain_a / fund_a if fund_a > 0 else 0.0
                print("{:5d} {} {} {:9.4f} {:10.4f} {:9.3f} {:7.3f} {:7.2f} {:4d} {:3d} {:6d} {:6.1f} {:7d} {}  {:.3f} {:.3f} {:.3f}".format(
                    time.ticks_diff(now_ms, start_ms) // 1000, fmt_c(hot_c), fmt_c(cold_c), fund_a, plain_a,
                    ratio, gpm, hz, new_edges, blocks, reduce_us, idle_pct, gc.mem_free(), overruns,
                    hot / n_all * VOLTS_PER_COUNT, cold / n_all * VOLTS_PER_COUNT,
                    (2048 + ct_sum / n_all) * VOLTS_PER_COUNT))
            else:
                print("no complete ADC block this tick (overruns {})".format(overruns))
            if machine.mem32[adc_tc] < SPS_PER_CHANNEL * nch * 60:
                print("ADC DMA count nearly spent: re-run the probe")
    except KeyboardInterrupt:
        pass
    finally:
        machine.mem32[ADC_CS] = CS_EN
        machine.mem32[ADC_FCS] = 0
        sm.active(0)
        if test_pwm is not None:
            test_pwm.deinit()
        adc_dma.close()
        hall_dma.close()
        # Keep the rings alive until the DMA channels are closed.
        adc_raw = hall_raw = None
        print("stopped")


main()
