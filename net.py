import gc
import machine
import network
import os
import ujson
import urequests
import utime

CONNECT_TIMEOUT_S = 10
"""The bound on one association attempt."""
CONNECT_ATTEMPTS = 3
"""Associations tried per connect, each from active(False): on the Pico W
the first association after a boot times out on most boots and the next
one completes within seconds."""
POST_TIMEOUT_S = 5
"""The bound on one post, Pico W only: at most half the heartbeat period,
so a stalled post never overlaps the next heartbeat. The Wiznet driver
blocks inside SPI and takes no timeout; a stalled Wiznet post is caught
by the scada's rail cycle."""
HEARTBEAT_PERIOD_S = 10
FAILURES_PER_RECOVERY_STEP = 2
"""Failed posts in a row before the link is rebuilt, and again after the
rebuild before the pico resets itself."""
SELF_RESET_BUDGET_S = 60
"""Uptime a pico waits before its next self-reset, doubled for each
self-reset in a row, capped at SELF_RESET_BUDGET_MAX_S."""
SELF_RESET_BUDGET_MAX_S = 480
SELF_RESET_MARKER = 0x5E1F5E1F
"""Written to watchdog scratch 0 before every machine.reset(); it
survives the reboot and clears on power-on. Scratch 1 counts the
connectivity self-resets in a row. Scratch 0..3 are free to us; the
SDK's reboot uses 4..7."""


def watchdog_scratch_addr(index):
    base = 0x400D8000 if "RP2350" in os.uname().machine else 0x40058000
    return base + 0x0C + 4 * index


def read_reset_cause():
    """Why this boot happened, as a pico.reset.cause value, and the number
    of connectivity self-resets in a row. Clears the marker; a boot that
    is not a self-reset also clears the count."""
    marker_addr = watchdog_scratch_addr(0)
    count_addr = watchdog_scratch_addr(1)
    if machine.mem32[marker_addr] == SELF_RESET_MARKER:
        machine.mem32[marker_addr] = 0
        return "SelfReset", machine.mem32[count_addr]
    machine.mem32[count_addr] = 0
    if machine.reset_cause() == machine.WDT_RESET:
        return "Watchdog", 0
    return "PowerOn", 0


def self_reset(count_it):
    """machine.reset() with the marker set, so the next boot reports
    SelfReset. Only the connectivity self-reset counts toward the backoff.
    Called from the main loop only, never from a timer callback, so it
    cannot interrupt a flash write."""
    machine.mem32[watchdog_scratch_addr(0)] = SELF_RESET_MARKER
    if count_it:
        count_addr = watchdog_scratch_addr(1)
        machine.mem32[count_addr] = machine.mem32[count_addr] + 1
    machine.reset()


def mac_address(nic):
    return ":".join("{:02x}".format(b) for b in nic.config("mac"))


class Link:
    """The pico's one link, wifi or ethernet, and the failure count that
    every post feeds. Two failed posts in a row rebuild the link; two
    more after the rebuild ask for a self-reset, held until the uptime
    budget the self-reset count sets has passed."""

    def __init__(self, kind, wifi_name=None, wifi_password=None, self_reset_count=0, country=None):
        self.kind = kind
        self.wifi_name = wifi_name
        self.wifi_password = wifi_password
        self.country = country
        """The site's two-letter country code, which sets the WiFi channels
        the radio may use: channels 12 and 13 exist in GB and the EU, not
        in the US or MicroPython's worldwide default. None keeps that
        default."""
        self.self_reset_count = self_reset_count
        self.failures = 0
        self.rebuilt = False
        self.rebuilds = 0
        """Rebuilds since boot; a reader that saw a different count knows
        the link came back and may retry at once."""
        self.nic = None

    def connect(self, timeout_s=CONNECT_TIMEOUT_S):
        if self.kind == "wifi":
            self.connect_wifi(timeout_s)
        else:
            self.connect_ethernet(timeout_s)

    def connect_wifi(self, timeout_s):
        """Up to CONNECT_ATTEMPTS associations, each from active(False):
        the first association after a boot times out on most boots and
        one that starts over from inactive completes."""
        if self.country:
            network.country(self.country)
        if self.nic is None:
            self.nic = network.WLAN(network.STA_IF)
        attempt = 0
        while not self.nic.isconnected():
            attempt += 1
            self.nic.active(False)
            self.nic.active(True)
            # Mains-powered: the radio's default power saving only costs
            # latency and dropped frames on a marginal link.
            self.nic.config(pm=network.WLAN.PM_NONE)
            print("Connecting to wifi...")
            self.nic.connect(self.wifi_name, self.wifi_password)
            start = utime.time()
            while not self.nic.isconnected():
                if utime.time() - start > timeout_s:
                    if attempt >= CONNECT_ATTEMPTS:
                        raise RuntimeError(f"Failed to connect to WiFi ({attempt} timeouts)")
                    print(f"Wifi association timed out (attempt {attempt})")
                    break
                utime.sleep_ms(500)
        print(f"Connected to wifi {self.wifi_name}")

    def connect_ethernet(self, timeout_s):
        if self.nic is None:
            self.nic = network.WIZNET5K()
        for _ in range(3):
            try:
                self.nic.active(True)
                break
            except:
                utime.sleep_ms(500)
        if not self.nic.isconnected():
            print("Connecting to Ethernet...")
            self.nic.ifconfig("dhcp")
            start = utime.time()
            while not self.nic.isconnected():
                if utime.time() - start > timeout_s:
                    raise RuntimeError("Failed to connect to Ethernet (timeout)")
                utime.sleep_ms(500)
        print("Connected to Ethernet")

    def is_up(self):
        return self.nic is not None and self.nic.isconnected()

    def mac_address(self):
        if self.nic is None:
            self.nic = network.WLAN(network.STA_IF) if self.kind == "wifi" else network.WIZNET5K()
        return mac_address(self.nic)

    def rssi_dbm(self):
        """The WiFi link's signal strength in dBm; None on a wired link or
        with no link up."""
        if self.kind != "wifi" or not self.is_up():
            return None
        return self.nic.status("rssi")

    def post_timeout_s(self):
        return POST_TIMEOUT_S if self.kind == "wifi" else None

    def heard(self):
        """A post got a 200: the failure count, the rebuild and the
        self-reset count all start over."""
        self.failures = 0
        self.rebuilt = False
        if self.self_reset_count:
            self.self_reset_count = 0
            machine.mem32[watchdog_scratch_addr(1)] = 0

    def failed(self):
        self.failures += 1

    def needs_rebuild(self):
        return not self.rebuilt and self.failures >= FAILURES_PER_RECOVERY_STEP

    def wants_reset(self):
        return self.rebuilt and self.failures >= 2 * FAILURES_PER_RECOVERY_STEP

    def reset_budget_s(self):
        if self.self_reset_count == 0:
            return 0
        return min(SELF_RESET_BUDGET_S * 2 ** (self.self_reset_count - 1), SELF_RESET_BUDGET_MAX_S)

    def rebuild(self):
        """Tear the link down and bring it up again: both kinds deactivate
        the chip before letting go of it, then wifi reassociates and
        ethernet re-inits the chip; both take DHCP again. A Wiznet chip
        re-inited while still active reports a frame in flight
        (`wiznet5k_send_ethernet: fatal error -5`)."""
        self.rebuilt = True
        self.rebuilds += 1
        print(f"Rebuilding {self.kind} link after {self.failures} failed posts")
        try:
            if self.kind == "wifi":
                if self.nic is not None:
                    self.nic.active(False)
                self.nic = None
                self.connect_wifi(CONNECT_TIMEOUT_S)
            else:
                if self.nic is not None:
                    try:
                        self.nic.active(False)
                    except Exception:
                        pass
                self.nic = None
                self.connect_ethernet(CONNECT_TIMEOUT_S)
        except Exception as e:
            print(f"Rebuild failed ({e})")

    def recover(self, uptime_s):
        """The main loop's recovery step. Main loop only: the rebuild and
        the self-reset happen here, never from a timer callback, so every
        flash write has completed."""
        if self.wants_reset():
            if uptime_s >= self.reset_budget_s():
                print(f"Self-reset after {self.failures} failed posts ({self.self_reset_count} in a row before this)")
                self_reset(count_it=True)
        elif self.needs_rebuild():
            self.rebuild()


class HttpClient:
    """Posts to the scada; every post's outcome feeds the link, 200 as
    heard, anything else as a failure."""

    def __init__(self, base_url, link):
        self.base_url = base_url.rstrip("/")
        self.link = link

    def _close(self, r):
        if r:
            try:
                r.close()
            except:
                pass

    def send(self, url, body):
        timeout_s = self.link.post_timeout_s()
        if timeout_s is None:
            return urequests.post(url, data=body, headers={"Content-Type": "application/json"})
        return urequests.post(url, data=body, headers={"Content-Type": "application/json"}, timeout=timeout_s)

    def post(self, path, payload, mode=0):
        # mode: 0=ignore body, 1=json, 2=bytes
        url = self.base_url + path
        body = ujson.dumps(payload)

        r = None
        status = None
        text = None
        content = None

        try:
            r = self.send(url, body)
            status = r.status_code
            if status == 200:
                if mode == 2:
                    content = r.content
                elif mode == 1:
                    text = r.text
        except:
            self.link.failed()
            return None, None
        finally:
            self._close(r)

        if status == 200:
            self.link.heard()
        else:
            self.link.failed()

        if mode == 1 and text:
            try:
                result = ujson.loads(text)
            except:
                result = None
            gc.collect()
            return status, result

        if mode == 2:
            gc.collect()
            return status, content

        gc.collect()
        return status, None

    def post_fire_and_forget(self, path, payload):
        url = self.base_url + path
        body = ujson.dumps(payload)

        r = None
        try:
            r = self.send(url, body)
            status = r.status_code
        except:
            self.link.failed()
            return None
        finally:
            self._close(r)
            gc.collect()
        if status == 200:
            self.link.heard()
        else:
            self.link.failed()
        return status


class Heartbeat:
    """A pico.heartbeat every HEARTBEAT_PERIOD_S. The timer callback only
    marks one due; the main loop sends it, since a timer callback cannot
    do network I/O. One due while the loop was busy goes as soon as the
    loop returns."""

    def __init__(self, http, actor_node_name, hw_uid, reset_cause):
        self.http = http
        self.actor_node_name = actor_node_name
        self.hw_uid = hw_uid
        self.reset_cause = reset_cause
        self.boot_s = utime.time()
        self.due = False
        self.timer = machine.Timer(-1)

    def start_timer(self):
        self.timer.init(
            period=HEARTBEAT_PERIOD_S * 1000,
            mode=machine.Timer.PERIODIC,
            callback=self.mark_due,
        )

    def mark_due(self, timer):
        self.due = True

    def uptime_s(self):
        return utime.time() - self.boot_s

    def post(self):
        self.due = False
        payload = {
            "HwUid": self.hw_uid,
            "UptimeS": self.uptime_s(),
            "ResetCause": self.reset_cause,
            "TypeName": "pico.heartbeat",
            "Version": "001",
        }
        rssi = self.http.link.rssi_dbm()
        if rssi is not None:
            payload["RssiDbm"] = rssi
        return self.http.post_fire_and_forget(f"/{self.actor_node_name}/pico-heartbeat", payload)

    def send_if_due(self):
        """True when a heartbeat went out on this pass."""
        if not self.due:
            return False
        self.post()
        return True
