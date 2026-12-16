"""The micropython module as the firmware uses it. A viper function runs
as plain Python: its pointer casts and uint are installed as builtins
here, with viper's 32-bit wraparound on every pointer store."""

import builtins
import sys


def viper(function):
    return function


def native(function):
    return function


def const(value):
    return value


class Ptr32:
    """A viper ptr32: 32-bit words, read back signed; a store keeps the
    low 32 bits, as viper's does."""

    def __init__(self, buffer):
        self.words = memoryview(buffer).cast("B").cast("i")

    def __getitem__(self, index):
        return self.words[index]

    def __setitem__(self, index, value):
        value &= 0xFFFFFFFF
        self.words[index] = value - (1 << 32) if value >= 1 << 31 else value


def ptr16(buffer):
    return memoryview(buffer).cast("B").cast("H")


def uint(value):
    return value & 0xFFFFFFFF


builtins.__dict__.update(ptr16=ptr16, ptr32=Ptr32, uint=uint)


def print_exception(exception):
    """MicroPython's sys.print_exception, which CPython's sys lacks."""
    import traceback

    traceback.print_exception(exception)


sys.__dict__["print_exception"] = print_exception
