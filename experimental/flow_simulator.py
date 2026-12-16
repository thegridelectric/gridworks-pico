"""Flow meter simulator: a pico that plays hall pulses into a BTU meter's
flow input, for the bench.

The rates in RATES_HZ play in turn, DWELL_S seconds each. Each line
printed is the rate the hardware actually runs, with the gpm a meter at
GALLONS_PER_PULSE should read.

With BOUNCES false the pulses are a PWM square wave. With BOUNCES true a
PIO state machine plays one period, sample by sample, with contact bounce
at both edges and a stray glitch in the middle of the high half, every
glitch shorter than the meter's minimum pulse width: a meter that filters
them reads the same gpm as for clean pulses.

Wire PULSE_PIN to the meter's flow signal (Gw101 J5-3) and the grounds
together (J5-2). Stop with Ctrl-C; the pin is released.
"""

from array import array

import machine
import rp2
import utime

PULSE_PIN = 22
RATES_HZ = (50, 15)
DWELL_S = 10
GALLONS_PER_PULSE = 0.0009
BOUNCES = True
PWM_MIN_HZ = 8
"""Below about 7.5 Hz the RP2040's PWM divider runs out of range."""

# Glitches as (level, microseconds) runs, each under the meter's 300 us
# minimum width. The fall starts the low half, the rise the high half.
BOUNCE_AT_FALL = ((0, 50), (1, 40), (0, 30), (1, 60), (0, 20), (1, 25))
BOUNCE_AT_RISE = ((1, 40), (0, 50), (1, 30), (0, 20))
GLITCH_IN_HIGH = ((0, 100),)
TARGET_TICK_US = 16
"""About how long each played sample lasts; the exact length makes one
period a whole number of 32-bit words."""


@rp2.asm_pio(
    out_init=rp2.PIO.OUT_LOW,
    out_shiftdir=rp2.PIO.SHIFT_RIGHT,
    autopull=True,
    pull_thresh=32,
    fifo_join=rp2.PIO.JOIN_TX,
)
def player():
    out(pins, 1)


def bounced_period(hz):
    """(state machine frequency, words): one period of pulse, high half
    then low half, as bits played least significant first."""
    words = max(1, round(1_000_000 / (hz * 32 * TARGET_TICK_US)))
    bits = 32 * words
    tick_us = 1_000_000 / (hz * bits)
    levels = bytearray(bits)

    def paint(start_bit, runs):
        at = start_bit
        for level, us in runs:
            n = max(1, round(us / tick_us))
            for i in range(at, min(at + n, bits)):
                levels[i] = level
            at += n

    half = bits // 2
    levels[0:half] = b"\x01" * half
    paint(0, BOUNCE_AT_RISE)
    paint(half // 2, GLITCH_IN_HIGH)
    paint(half, BOUNCE_AT_FALL)
    out = array("I", [0] * words)
    for i, level in enumerate(levels):
        if level:
            out[i // 32] |= 1 << (i % 32)
    return hz * bits, out


def play_pwm(pin, hz):
    pwm = machine.PWM(pin)
    pwm.freq(hz)
    pwm.duty_u16(32768)
    actual = pwm.freq()
    report(actual)
    try:
        utime.sleep(DWELL_S)
    finally:
        pwm.deinit()


def play_bounced(pin, hz):
    freq, period = bounced_period(hz)
    sm = rp2.StateMachine(0, player, freq=freq, out_base=pin)
    sm.active(1)
    report(hz)
    try:
        end = utime.ticks_add(utime.ticks_ms(), DWELL_S * 1000)
        while utime.ticks_diff(end, utime.ticks_ms()) > 0:
            sm.put(period)
    finally:
        sm.active(0)
        machine.Pin(PULSE_PIN, machine.Pin.OUT, value=0)


def report(hz):
    gpm = hz * GALLONS_PER_PULSE * 60
    print("{} Hz{} -> expect {:.3f} gpm (GpmTimes100 {})".format(
        hz, " with bounces" if BOUNCES else "", gpm, round(gpm * 100)))


for hz in RATES_HZ:
    if not BOUNCES and hz < PWM_MIN_HZ:
        raise ValueError("{} Hz is below what the PWM hardware reaches ({} Hz)".format(hz, PWM_MIN_HZ))

pin = machine.Pin(PULSE_PIN)
while True:
    for hz in RATES_HZ:
        if BOUNCES:
            play_bounced(pin, hz)
        else:
            play_pwm(pin, hz)
