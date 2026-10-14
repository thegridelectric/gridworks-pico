"""WLAN and WIZNET5K stand-ins. A link is up when the test says so; a
connect() succeeds unless `associates` is False, and every rebuild is
counted so a test can see it happened."""

STA_IF = 0

associates = True
rebuilds = 0


class Nic:
    def __init__(self):
        global rebuilds
        rebuilds += 1
        self.is_active = False
        self.connected = False

    def active(self, on=None):
        if on is None:
            return self.is_active
        self.is_active = on
        if not on:
            self.connected = False

    def isconnected(self):
        return self.connected

    def config(self, key):
        if key == "mac":
            return bytes.fromhex("28cdc10f3a20")
        raise ValueError(key)


class WLAN(Nic):
    def __init__(self, interface=STA_IF):
        super().__init__()

    def connect(self, name, password):
        self.connected = associates


class WIZNET5K(Nic):
    def ifconfig(self, mode):
        self.connected = associates
