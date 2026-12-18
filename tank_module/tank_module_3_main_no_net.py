import os
import machine
from machine import Pin
import utime
import ujson
import ubinascii

# ---------------------------------
# Inline net.py code
# ---------------------------------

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

# ---------------------------------
# End of net.py
# ---------------------------------

# ---------------------------------
# Constants and helper functions
# ---------------------------------

# Configuration files
COMMS_CONFIG_FILE = "comms_config.json"
APP_CONFIG_FILE = "app_config.json"

# Default parameters
DEFAULT_ACTOR_NAME = "tank"
DEFAULT_ASYNC_CAPTURE_DELTA_MICRO_VOLTS = 500
DEFAULT_CAPTURE_PERIOD_S = 60
DEFAULT_SAMPLES = 1000
DEFAULT_NUM_SAMPLE_AVERAGES = 10

# Pin numbers
ADC0_PIN = 26
ADC1_PIN = 27
ADC2_PIN = 28

# Other constants
PARAMS_RETRY_S = 30
FIRMWARE_COMMIT = "3b553be32b21cc652c13db0abef36ee3e0725319-dirty"
"""Stamped by provisioner_generator.py with the commit the build is generated from."""
ADC_REF_UV = 3_300_000

PICO_BOARD_VARIANTS = (
    "PicoWiznetEth2040",
    "PicoWiznetEth2350",
    "PicoRaspberryWifi2040",
    "Unknown",
)


def _atomic_write(path, data):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
    os.sync()
    os.rename(tmp, path)
    os.sync()


# ---------------------------------
# Main class
# ---------------------------------

class TankModule3:
    def __init__(self):
        # Unique ID
        pico_unique_id = ubinascii.hexlify(machine.unique_id()).decode()[-6:]
        self.hw_uid = f"pico_{pico_unique_id}"

        # Pins
        Pin(ADC0_PIN, Pin.IN)
        Pin(ADC1_PIN, Pin.IN)
        Pin(ADC2_PIN, Pin.IN)
        self.adc0 = machine.ADC(ADC0_PIN)
        self.adc1 = machine.ADC(ADC1_PIN)
        self.adc2 = machine.ADC(ADC2_PIN)

        # Load configurations
        self.load_comms_config()
        try:
            with open(APP_CONFIG_FILE, "r") as f:
                app_config = ujson.load(f)
        except:
            app_config = {}
        self.load_app_config(app_config)
        self.reset_cause, self_reset_count = read_reset_cause()
        self.link = Link(self.wifi_or_ethernet, self.wifi_name, self.wifi_password, self_reset_count, country=self.country)
        self.http = HttpClient(self.base_url, self.link)
        self.heartbeat = Heartbeat(self.http, self.actor_node_name, self.hw_uid, self.reset_cause)

        # Measuring and repoting voltages
        self.prev_mv0 = -1
        self.prev_mv1 = -1
        self.prev_mv2 = -1
        self.mv0 = None
        self.mv1 = None
        self.mv2 = None
        self.node_names = []
        self.microvolts_posted_time = utime.time()
        self.data_hold = False
        """A data post failed; no data post goes before the next
        heartbeat, so the failure count runs on the heartbeat's clock."""

        # Synchronous reporting on the minute
        self.capture_offset_seconds = 0
        self.sync_flag = False
        self.sync_timer_first_period_done = False
        self.sync_report_timer = machine.Timer(-1)

    def set_names(self):
        if self.actor_node_name is None:
            raise Exception("Needs actor node name or pico number to run. Reboot!")
        self.node_names = [
            f"{self.actor_node_name}-depth1", 
            f"{self.actor_node_name}-depth2",
            f"{self.actor_node_name}-depth3"
        ]

    # ---------------------------------
    # Communication
    # ---------------------------------

    def load_comms_config(self):
        '''Load the communication configuration file (WiFi/Ethernet and API URL)'''
        try:
            with open(COMMS_CONFIG_FILE, "r") as f:
                comms_config = ujson.load(f)
        except (OSError, ValueError) as e:
            raise RuntimeError(f"Error loading comms_config file: {e}")
        self.wifi_or_ethernet = comms_config.get("WifiOrEthernet", 'wifi')
        self.pico_board_variant = self.determine_pico_board_variant(comms_config.get("PicoBoardVariant"))
        self.wifi_name = comms_config.get("WifiName", None)
        self.wifi_password = comms_config.get("WifiPassword", None)
        # Absent on a pico provisioned before the field: the radio keeps
        # MicroPython's worldwide channels.
        self.country = comms_config.get("Country")
        self.base_url = comms_config.get("BaseUrl")
        if self.wifi_or_ethernet=='wifi':
            if self.wifi_name is None:
                raise KeyError("WifiName not found in comms_config.json")
            if self.wifi_password is None:
                raise KeyError("WifiPassword not found in comms_config.json")
        elif self.wifi_or_ethernet=='ethernet':
            pass
        else:
            raise KeyError("WifiOrEthernet must be either 'wifi' or 'ethernet' in comms_config.json")
        if self.base_url is None:
            raise KeyError("BaseUrl not found in comms_config.json")

    def determine_pico_board_variant(self, configured):
        '''The physical board, as a pico.board.variant enum value.
        comms_config.json wins when the provisioner wrote one; otherwise
        derive it from os.uname().machine, with WifiOrEthernet as the
        tiebreak between the two RP2040 boards. Unknown when neither
        settles it.'''
        if configured in PICO_BOARD_VARIANTS:
            return configured
        machine_str = os.uname().machine
        if "RP2350" in machine_str:
            return "PicoWiznetEth2350"
        elif machine_str=="Raspberry Pi Pico W with RP2040":
            return "PicoRaspberryWifi2040"
        elif machine_str=="W5500-EVB-Pico with RP2040":
            return "PicoWiznetEth2040"
        return "Unknown"

    # ---------------------------------
    # Parameters
    # ---------------------------------
    
    def load_app_config(self, app_config):
        '''
        Set parameters to their value in the app_config file if it is specified
        Otherwise set them to their default value
        '''
        self.actor_node_name = app_config.get("ActorNodeName", DEFAULT_ACTOR_NAME)
        self.async_capture_delta_micro_volts = app_config.get("AsyncCaptureDeltaMicroVolts", DEFAULT_ASYNC_CAPTURE_DELTA_MICRO_VOLTS)
        self.capture_period_s = app_config.get("CapturePeriodS", DEFAULT_CAPTURE_PERIOD_S)
        self.samples = app_config.get("Samples", DEFAULT_SAMPLES)
        self.num_sample_averages = app_config.get("NumSampleAverages", DEFAULT_NUM_SAMPLE_AVERAGES)

    def save_app_config(self, config_dict):
        try:
            _atomic_write(APP_CONFIG_FILE, ujson.dumps(config_dict).encode())
        except Exception as e:
            print(f"Error saving app config: {e}")

    def current_tank_module_params(self):
        return {
            "HwUid": self.hw_uid,
            "ActorNodeName": self.actor_node_name,
            "CapturePeriodS": self.capture_period_s,
            "Samples": self.samples,
            "NumSampleAverages": self.num_sample_averages,
            "AsyncCaptureDeltaMicroVolts": self.async_capture_delta_micro_volts,
            "PicoBoardVariant": self.pico_board_variant,
            "MicropythonVersion": os.uname().release,
            "FirmwareCommit": FIRMWARE_COMMIT,
            "MacAddress": self.link.mac_address(),
            "TypeName": "tank.module.params",
            "Version": "210"
        }

    def update_app_config(self, late=False):
        current = self.current_tank_module_params()
        status, updated_config = self.http.post(
            f"/{self.actor_node_name}/tank-module-params",
            current,
            mode=1
        )
        if status != 200 or not updated_config:
            return False

        PARAM_KEYS = (
            "ActorNodeName",
            "CapturePeriodS",
            "Samples",
            "NumSampleAverages",
            "AsyncCaptureDeltaMicroVolts",
        )

        changed = any(
            k in updated_config and updated_config[k] != current[k]
            for k in PARAM_KEYS
        )

        if not changed:
            return True

        new_config = {
            k: updated_config.get(k, current[k])
            for k in PARAM_KEYS
        }

        self.save_app_config(new_config)
        if late:
            self_reset(count_it=False)
        self.load_app_config(new_config)

        offset = updated_config.get("CaptureOffsetS")
        if isinstance(offset, (int, float)) and 0 <= offset < self.capture_period_s:
            self.capture_offset_seconds = offset
        return True

    # ---------------------------------
    # Code updates
    # ---------------------------------

    def update_code(self):
        payload = {
            "HwUid": self.hw_uid,
            "ActorNodeName": self.actor_node_name,
            "TypeName": "new.code",
            "Version": "100"
        }
        status, content = self.http.post(
            f"/{self.actor_node_name}/code-update",
            payload,
            mode=2  # raw bytes
        )
        if status != 200 or not content:
            return

        # JSON response → no update pending
        if content.startswith(b"{"):
            return

        try:
            _atomic_write("main_update.py", content)
            self_reset(count_it=False)
        except Exception as e:
            print("Code update failed:", e)

    # ---------------------------------
    # Measuring microvolts
    # ---------------------------------

    def adc_micros(self, adc):
        samples = self.samples
        averages = self.num_sample_averages
        total_microvolts = 0
        denom = 65535 * samples
        read = adc.read_u16

        for _ in range(averages):
            total = 0
            for _ in range(samples):
                total += read()

            microvolts = total * ADC_REF_UV // denom
            total_microvolts += microvolts

        return total_microvolts // averages
    
    # ---------------------------------
    # Posting microvolts
    # ---------------------------------

    def post_microvolts(self, idx=3):
        if idx==0:
            mv_list = [self.mv0]
        elif idx==1:
            mv_list = [self.mv1]
        elif idx==2:
            mv_list = [self.mv2]
        else:
            mv_list = [self.mv0, self.mv1, self.mv2]
        payload = {
            "HwUid": self.hw_uid,
            "AboutNodeNameList": [self.node_names[idx]] if idx<=2 else self.node_names,
            "MicroVoltsList": mv_list, 
            "TypeName": "microvolts", 
            "Version": "100"
        }
        
        status = self.http.post_fire_and_forget(
            f"/{self.actor_node_name}/microvolts",
            payload
        )
        if status != 200:
            self.data_hold = True
        self.microvolts_posted_time = utime.time()
        
    def sync_report(self, timer):
        self.sync_flag = True

    def start_sync_report_timer(self):
        '''The first period is the capture offset, so the sync reports
        fall on the layout's phase without a sleep at boot; the main loop
        sets the capture period as the timer's period at the first tick.'''
        first_period_ms = round(self.capture_offset_seconds * 1000) or self.capture_period_s * 1000
        self.sync_report_timer.init(
            period=first_period_ms,
            mode=machine.Timer.PERIODIC,
            callback=self.sync_report
        )

    def main_loop(self):
        while True:
            self.loop_once()
            utime.sleep_ms(100)

    def loop_once(self):
        """One pass of the main loop: the heartbeat, the link's recovery
        step, the params retry and the voltage posts, every network call
        from here and never from a timer callback."""
        if self.heartbeat.send_if_due():
            self.data_hold = False
        self.link.recover(self.heartbeat.uptime_s())
        if self.sync_flag and not self.sync_timer_first_period_done:
            self.sync_timer_first_period_done = True
            self.sync_report_timer.init(
                period=self.capture_period_s * 1000,
                mode=machine.Timer.PERIODIC,
                callback=self.sync_report
            )
        if (not self.params_answered
                and self.link.is_up()
                and (utime.time() - self.last_params_try > PARAMS_RETRY_S
                     or self.link.rebuilds != self.rebuilds_at_params_try)):
            self.last_params_try = utime.time()
            self.rebuilds_at_params_try = self.link.rebuilds
            self.params_answered = self.update_app_config(late=True)
        self.mv0 = self.adc_micros(self.adc0)
        self.mv1 = self.adc_micros(self.adc1)
        self.mv2 = self.adc_micros(self.adc2)
        if self.data_hold:
            return
        if abs(self.mv0 - self.prev_mv0) > self.async_capture_delta_micro_volts:
            self.post_microvolts(idx=0)
            self.prev_mv0 = self.mv0
        if abs(self.mv1 - self.prev_mv1) > self.async_capture_delta_micro_volts:
            self.post_microvolts(idx=1)
            self.prev_mv1 = self.mv1
        if abs(self.mv2 - self.prev_mv2) > self.async_capture_delta_micro_volts:
            self.post_microvolts(idx=2)
            self.prev_mv2 = self.mv2
        if self.sync_flag:
            self.sync_flag = False
            self.post_microvolts()

    def boot(self):
        """Join the LAN, say we are alive, then the two boot posts."""
        try:
            self.link.connect()
        except Exception as e:
            print(f"Initial connect failed ({e})")
        self.heartbeat.post()
        self.heartbeat.start_timer()
        self.update_code()
        self.params_answered = self.update_app_config()
        self.last_params_try = utime.time()
        self.rebuilds_at_params_try = self.link.rebuilds
        self.set_names()
        self.mv0 = self.adc_micros(self.adc0)
        self.mv1 = self.adc_micros(self.adc1)
        self.mv2 = self.adc_micros(self.adc2)
        self.post_microvolts()
        self.start_sync_report_timer()

    def start(self):
        self.boot()
        self.main_loop()

if __name__ == "__main__":
    t = TankModule3()
    t.start()
