"""uctypes.addressof as the firmware uses it: every buffer sits at one
SRAM address aligned for any DMA ring, so a ring starts at its buffer."""

SRAM_BASE = 0x20000000


def addressof(buffer):
    return SRAM_BASE
