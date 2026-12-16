"""WLAN and WIZNET5K stand-ins. A link is up when the test says so; a
connect() succeeds unless `associates` is False, and every rebuild is
counted so a test can see it happened."""

STA_IF = 0

country_code = None
"""What network.country() was last set to."""

associates = True
failed_associations_ahead = 0
rebuilds = 0
nics = []


def link_is_up():
    """Whether any NIC is connected; urequests refuses a post otherwise,
    as the real stack does."""
    return any(nic.connected for nic in nics)


def country(code=None):
    global country_code
    if code is None:
        return country_code
    country_code = code


def set_associates(value):
    """Whether the next connect() or ifconfig('dhcp') brings the link
    up; a test's stand-in for the access point."""
    global associates
    associates = value


def fail_next_associations(count):
    """The next `count` connect() calls leave the link down, then
    association works again: the Pico W's first association after a
    boot."""
    global failed_associations_ahead
    failed_associations_ahead = count


class Nic:
    def __init__(self):
        global rebuilds
        rebuilds += 1
        nics.append(self)
        self.is_active = False
        self.connected = False
        self.deactivations = 0
        self.settings = {}
        """What config(name=value) set."""

    def active(self, on=None):
        if on is None:
            return self.is_active
        if not on and self.is_active:
            self.deactivations += 1
        self.is_active = on
        if not on:
            self.connected = False

    def isconnected(self):
        return self.connected

    def config(self, key=None, **settings):
        if settings:
            self.settings.update(settings)
            return None
        if key == "mac":
            return bytes.fromhex("28cdc10f3a20")
        raise ValueError(key)


class WLAN(Nic):
    PM_NONE = 0x10
    rssi_dbm = -74
    """What status("rssi") reports; a test may change it."""

    def __init__(self, interface=STA_IF):
        super().__init__()

    def status(self, key):
        if key == "rssi":
            return self.rssi_dbm
        raise ValueError(key)

    def connect(self, name, password):
        global failed_associations_ahead
        if failed_associations_ahead:
            failed_associations_ahead -= 1
            self.connected = False
            return
        self.connected = associates


class WIZNET5K(Nic):
    def ifconfig(self, mode):
        self.connected = associates
