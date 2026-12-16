"""The machine module as the firmware uses it: pins and ADCs that read a
constant, timers the test fires by hand, watchdog scratch registers as a
dict, and a reset() that raises so the test sees it."""

PWRON_RESET = 1
HARD_RESET = 2
WDT_RESET = 3
SOFT_RESET = 4

reset_cause_value = PWRON_RESET


class ResetRequestedError(Exception):
    """machine.reset() was called; the chip would reboot here."""


class Mem32:
    def __init__(self):
        self.words = {}
        self.reads = []
        """Every address read, in order, so a test can check a register
        sequence."""

    def __getitem__(self, addr):
        self.reads.append(addr)
        return self.words.get(addr, 0)

    def __setitem__(self, addr, value):
        self.words[addr] = value & 0xFFFFFFFF

    def power_on(self):
        self.words.clear()
        self.reads.clear()


mem32 = Mem32()


def unique_id():
    return bytes.fromhex("e66118604b3a202a")


def reset_cause():
    return reset_cause_value


def set_reset_cause(value):
    """What the next reset_cause() reports; a test's stand-in for the
    hardware's reason for the boot."""
    global reset_cause_value
    reset_cause_value = value


def reset():
    raise ResetRequestedError()


class Pin:
    IN = 0
    OUT = 1
    PULL_UP = 2

    def __init__(self, pin, mode=IN, pull=None):
        self.pin = pin


class ADC:
    reading_u16 = 32768

    def __init__(self, pin):
        self.pin = pin

    def read_u16(self):
        return self.reading_u16


class Timer:
    PERIODIC = 1
    ONE_SHOT = 0
    timers = []

    def __init__(self, id=-1):
        self.period = None
        self.mode = None
        self.callback = None
        Timer.timers.append(self)

    def init(self, period=None, mode=PERIODIC, callback=None):
        self.period = period
        self.mode = mode
        self.callback = callback

    def deinit(self):
        self.callback = None

    def fire(self):
        if self.callback is not None:
            self.callback(self)
