"""The rp2 module as the firmware uses it: a PIO program decorator that
leaves the program unassembled, state machines that record what they are
given, and DMA channels whose remaining count a test lowers by hand to say
how much the hardware has written. Configuring an active channel raises,
so a re-arm must stop the channel first."""


def asm_pio(**kwargs):
    def unassembled(program):
        return program

    return unassembled


class StateMachine:
    def __init__(self, id, program, freq=None, jmp_pin=None, **kwargs):
        self.id = id
        self.program = program
        self.freq = freq
        self.jmp_pin = jmp_pin
        self.sent = []
        self.running = False

    def put(self, value):
        self.sent.append(value)

    def active(self, value=None):
        if value is not None:
            self.running = bool(value)
        return self.running


class DMA:
    channels_claimed = 0

    def __init__(self):
        self.channel = DMA.channels_claimed
        DMA.channels_claimed += 1
        self.read = 0
        self.write = 0
        self.count = 0
        self.ctrl = None
        self.running = False

    def pack_ctrl(self, **fields):
        return fields

    def config(self, read=None, write=None, count=None, ctrl=None, trigger=False):
        if self.running:
            raise RuntimeError("config on an active DMA channel")
        self.read = read
        self.write = write
        self.count = count
        self.ctrl = ctrl
        self.running = trigger

    def active(self, value=None):
        if value is not None:
            self.running = bool(value)
        return self.running

    def close(self):
        self.running = False
