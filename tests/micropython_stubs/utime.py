"""A fake clock. time() starts at a fixed epoch and moves only when the
firmware sleeps or a post times out."""

now_s = 1_700_000_000.0


def advance(seconds):
    global now_s
    now_s += seconds


def time():
    return int(now_s)


def sleep(seconds):
    advance(seconds)


def sleep_ms(ms):
    advance(ms / 1000)


def sleep_us(us):
    advance(us / 1_000_000)


def ticks_ms():
    return int(now_s * 1000) & 0x3FFFFFFF


def ticks_us():
    return int(now_s * 1_000_000) & 0x3FFFFFFF


def ticks_diff(a, b):
    return a - b
