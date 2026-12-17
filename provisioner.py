import machine
import ujson
import network
import utime
import urequests
import ubinascii
import os

PRIMARY_SCADA_IP = "192.168.2.200"

# Remove existing files
if 'boot.py' in os.listdir():
    os.remove('boot.py')
if 'app_config.json' in os.listdir():
    os.remove('app_config.json')
if 'comms_config.json' in os.listdir():
    os.remove('comms_config.json')
if 'main.py' in os.listdir():
    os.remove('main.py')
if 'main_previous.py' in os.listdir():
    os.remove('main_previous.py')
if 'net.py' in os.listdir():
    os.remove('net.py')

# *************************
# 1/3 - MAIN.PY PROVISION
# *************************

def write_net_py():
    net_code = """
import gc
import machine
import network
import os
import ujson
import urequests
import utime

CONNECT_TIMEOUT_S = 10
\"\"\"The bound on one association attempt.\"\"\"
CONNECT_ATTEMPTS = 3
\"\"\"Associations tried per connect, each from active(False): on the Pico W
the first association after a boot times out on most boots and the next
one completes within seconds.\"\"\"
POST_TIMEOUT_S = 5
\"\"\"The bound on one post, Pico W only: at most half the heartbeat period,
so a stalled post never overlaps the next heartbeat. The Wiznet driver
blocks inside SPI and takes no timeout; a stalled Wiznet post is caught
by the scada's rail cycle.\"\"\"
HEARTBEAT_PERIOD_S = 10
FAILURES_PER_RECOVERY_STEP = 2
\"\"\"Failed posts in a row before the link is rebuilt, and again after the
rebuild before the pico resets itself.\"\"\"
SELF_RESET_BUDGET_S = 60
\"\"\"Uptime a pico waits before its next self-reset, doubled for each
self-reset in a row, capped at SELF_RESET_BUDGET_MAX_S.\"\"\"
SELF_RESET_BUDGET_MAX_S = 480
SELF_RESET_MARKER = 0x5E1F5E1F
\"\"\"Written to watchdog scratch 0 before every machine.reset(); it
survives the reboot and clears on power-on. Scratch 1 counts the
connectivity self-resets in a row. Scratch 0..3 are free to us; the
SDK's reboot uses 4..7.\"\"\"


def watchdog_scratch_addr(index):
    base = 0x400D8000 if "RP2350" in os.uname().machine else 0x40058000
    return base + 0x0C + 4 * index


def read_reset_cause():
    \"\"\"Why this boot happened, as a pico.reset.cause value, and the number
    of connectivity self-resets in a row. Clears the marker; a boot that
    is not a self-reset also clears the count.\"\"\"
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
    \"\"\"machine.reset() with the marker set, so the next boot reports
    SelfReset. Only the connectivity self-reset counts toward the backoff.
    Called from the main loop only, never from a timer callback, so it
    cannot interrupt a flash write.\"\"\"
    machine.mem32[watchdog_scratch_addr(0)] = SELF_RESET_MARKER
    if count_it:
        count_addr = watchdog_scratch_addr(1)
        machine.mem32[count_addr] = machine.mem32[count_addr] + 1
    machine.reset()


def mac_address(nic):
    return ":".join("{:02x}".format(b) for b in nic.config("mac"))


class Link:
    \"\"\"The pico's one link, wifi or ethernet, and the failure count that
    every post feeds. Two failed posts in a row rebuild the link; two
    more after the rebuild ask for a self-reset, held until the uptime
    budget the self-reset count sets has passed.\"\"\"

    def __init__(self, kind, wifi_name=None, wifi_password=None, self_reset_count=0, country=None):
        self.kind = kind
        self.wifi_name = wifi_name
        self.wifi_password = wifi_password
        self.country = country
        \"\"\"The site's two-letter country code, which sets the WiFi channels
        the radio may use: channels 12 and 13 exist in GB and the EU, not
        in the US or MicroPython's worldwide default. None keeps that
        default.\"\"\"
        self.self_reset_count = self_reset_count
        self.failures = 0
        self.rebuilt = False
        self.rebuilds = 0
        \"\"\"Rebuilds since boot; a reader that saw a different count knows
        the link came back and may retry at once.\"\"\"
        self.nic = None

    def connect(self, timeout_s=CONNECT_TIMEOUT_S):
        if self.kind == "wifi":
            self.connect_wifi(timeout_s)
        else:
            self.connect_ethernet(timeout_s)

    def connect_wifi(self, timeout_s):
        \"\"\"Up to CONNECT_ATTEMPTS associations, each from active(False):
        the first association after a boot times out on most boots and
        one that starts over from inactive completes.\"\"\"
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
        \"\"\"The WiFi link's signal strength in dBm; None on a wired link or
        with no link up.\"\"\"
        if self.kind != "wifi" or not self.is_up():
            return None
        return self.nic.status("rssi")

    def post_timeout_s(self):
        return POST_TIMEOUT_S if self.kind == "wifi" else None

    def heard(self):
        \"\"\"A post got a 200: the failure count, the rebuild and the
        self-reset count all start over.\"\"\"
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
        \"\"\"Tear the link down and bring it up again: both kinds deactivate
        the chip before letting go of it, then wifi reassociates and
        ethernet re-inits the chip; both take DHCP again. A Wiznet chip
        re-inited while still active reports a frame in flight
        (`wiznet5k_send_ethernet: fatal error -5`).\"\"\"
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
        \"\"\"The main loop's recovery step. Main loop only: the rebuild and
        the self-reset happen here, never from a timer callback, so every
        flash write has completed.\"\"\"
        if self.wants_reset():
            if uptime_s >= self.reset_budget_s():
                print(f"Self-reset after {self.failures} failed posts ({self.self_reset_count} in a row before this)")
                self_reset(count_it=True)
        elif self.needs_rebuild():
            self.rebuild()


class HttpClient:
    \"\"\"Posts to the scada; every post's outcome feeds the link, 200 as
    heard, anything else as a failure.\"\"\"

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
    \"\"\"A pico.heartbeat every HEARTBEAT_PERIOD_S. The timer callback only
    marks one due; the main loop sends it, since a timer callback cannot
    do network I/O. One due while the loop was busy goes as soon as the
    loop returns.\"\"\"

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
        \"\"\"True when a heartbeat went out on this pass.\"\"\"
        if not self.due:
            return False
        self.post()
        return True

    """
    with open('net.py', 'w') as file:
        file.write(net_code)

def write_tank_module_3_main():
    main_code = """
import os
import machine
from machine import Pin
import utime
import ujson
import ubinascii

import net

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
FIRMWARE_COMMIT = "9e1b658f02f00b43dd656f2402399712cc100d49"
\"\"\"Stamped by provisioner_generator.py with the commit the build is generated from.\"\"\"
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
        self.reset_cause, self_reset_count = net.read_reset_cause()
        self.link = net.Link(self.wifi_or_ethernet, self.wifi_name, self.wifi_password, self_reset_count, country=self.country)
        self.http = net.HttpClient(self.base_url, self.link)
        self.heartbeat = net.Heartbeat(self.http, self.actor_node_name, self.hw_uid, self.reset_cause)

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
        \"\"\"A data post failed; no data post goes before the next
        heartbeat, so the failure count runs on the heartbeat's clock.\"\"\"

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
            net.self_reset(count_it=False)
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
            net.self_reset(count_it=False)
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
        \"\"\"One pass of the main loop: the heartbeat, the link's recovery
        step, the params retry and the voltage posts, every network call
        from here and never from a timer callback.\"\"\"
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
        \"\"\"Join the LAN, say we are alive, then the two boot posts.\"\"\"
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

    """
    with open('main.py', 'w') as file:
        file.write(main_code)

def write_btu_meter_main():
    main_code = """
import os
import machine
from machine import Pin
import utime
import ujson
import ubinascii
import math
from array import array
import micropython
import rp2
import uctypes
from sys import print_exception

import net

# ---------------------------------
# Constants and helper functions
# ---------------------------------

# Configuration files
COMMS_CONFIG_FILE = "comms_config.json"
APP_CONFIG_FILE = "app_config.json"

# Default parameters
DEFAULT_ACTOR_NAME = "primary-btu"
DEFAULT_CAPTURE_PERIOD_S = 60
DEFAULT_GALLONS_PER_PULSE = 0.0009
DEFAULT_ASYNC_CAPTURE_DELTA_GPM_X_100 = 10
DEFAULT_ASYNC_CAPTURE_DELTA_CELSIUS_X_100 = 20
DEFAULT_THERMISTOR_BETA = 3977

# Pin numbers
PULSE_PIN = 22
ADC0_PIN = 26 # Hot Temp
ADC1_PIN = 27 # Cold Temp
ADC2_PIN = 28 # Current Transformer
HOT_ADC, COLD_ADC, CT_ADC = 0, 1, 2

# Other constants
PARAMS_RETRY_S = 30
FIRMWARE_COMMIT = "9e1b658f02f00b43dd656f2402399712cc100d49"
\"\"\"Stamped by provisioner_generator.py with the commit the build is generated from.\"\"\"
FLOW_KEYS = ("FlowChannelName", "SendHz", "GallonsPerPulse", "AsyncCaptureDeltaGpmX100")
\"\"\"Present in app_config.json and the params post iff ReadFlow.\"\"\"
TEMPERATURE_KEYS = ("HotChannelName", "ColdChannelName", "ThermistorBeta", "AsyncCaptureDeltaCelsiusX100")
\"\"\"Present in app_config.json and the params post iff ReadTemps.\"\"\"
CT_KEYS = (
    "CtFundamentalChannelName",
    "CtPlainChannelName",
    "CtDeviceType",
    "MainsHz",
    "CtRatio",
    "CtPrimaryTurns",
    "CtBurdenOhms",
    "CtGainX1000",
    "AsyncCaptureDeltaCtMicroAmps",
)
\"\"\"Present in app_config.json and the params post iff ReadCt.\"\"\"
TEMP_KEYS = ("HotChannelName", "ColdChannelName")
\"\"\"The names a ReadTemps answer must carry for the thermistors to be read.\"\"\"
ADC_REF_V = 3.3
R_FIXED_KOHMS = 5.6
THERMISTOR_R0_KOHMS = 10
THERMISTOR_T0 = 298
THERMISTOR_RAIL_MARGIN_V = 0.05
\"\"\"A thermistor mean this close to either rail is an open or a short.\"\"\"
MIN_PLAUSIBLE_C = -30
MAX_PLAUSIBLE_C = 130
\"\"\"Outside this range no water in a pipe is; the read is a fault.\"\"\"

PICO_BOARD_VARIANTS = (
    "PicoWiznetEth2040",
    "PicoWiznetEth2350",
    "PicoRaspberryWifi2040",
    "Unknown",
)

# ---------------------------------
# Hardware capture
# ---------------------------------
# Flow and the ADC are captured by the chip's peripherals, not by the CPU:
# a PIO state machine timestamps hall edges and the ADC free-runs, each
# copied into a ring by DMA. Once a second the measure timer reduces what
# arrived. Nothing runs per pulse or per sample on the CPU.

IS_RP2350 = "RP2350" in os.uname().machine

ADC_CLOCK_HZ = 48_000_000
ADC_BASE = 0x400A0000 if IS_RP2350 else 0x4004C000
ADC_CS = ADC_BASE + 0x00
ADC_FCS = ADC_BASE + 0x08
ADC_FIFO = ADC_BASE + 0x0C
ADC_DIV = ADC_BASE + 0x10
ADC_CS_EN = 1 << 0
ADC_CS_START_MANY = 1 << 3
ADC_CS_READY = 1 << 8
ADC_CS_AINSEL_SHIFT = 12
ADC_CS_RROBIN_SHIFT = 16
ADC_FCS_EN = 1 << 0
ADC_FCS_DREQ_EN = 1 << 3
ADC_FCS_EMPTY = 1 << 8
ADC_FCS_UNDER_OVER = (1 << 10) | (1 << 11)
ADC_FCS_THRESH_1 = 1 << 24
ADC_FIFO_DEPTH = 8
ADC_READY_POLLS = 100
\"\"\"A conversion takes 2 us; a MicroPython register read takes longer.\"\"\"
DREQ_ADC = 48 if IS_RP2350 else 36
ADC_MID_COUNTS = 2048
\"\"\"The 12-bit code of half the ADC reference: the CT input's bias.\"\"\"
ADC_VOLTS_PER_COUNT = ADC_REF_V / 4095

ADC_SAMPLES_PER_CHANNEL_S = 900
\"\"\"A multiple of 300, so a second is a whole number of cycles at 50 and
60 Hz: 18 samples a cycle at 50 Hz, 15 at 60 Hz.\"\"\"
ADC_BLOCK_FRAMES = 180
\"\"\"One block is 0.2 s: 10 cycles at 50 Hz, 12 at 60 Hz. 180 x 2048^2 is
under 2^30, so the block's sum of squares is a small int.\"\"\"
CT_BIAS_TOLERANCE_V = 0.2
\"\"\"The CT channel's mean sits at the mid-rail bias; a mean further off
than this is a broken capture, not a current.\"\"\"
DFT_TABLE_SCALE = 1024

HALL_STATE_MACHINE = 0
\"\"\"PIO0 SM0. The Pico W's CYW43 driver prefers PIO1.\"\"\"
HALL_SM_FREQ = 3_000_000
\"\"\"Every PIO wait loop takes three cycles and counts the timebase once,
so the timebase counts microseconds.\"\"\"
HALL_MIN_WIDTH_US = 300
\"\"\"An edge counts once the pin has stayed low this long, and re-arms once
it has stayed high this long: shorter is bounce or noise.\"\"\"
HALL_SLIP_US = 4
\"\"\"Microseconds per counted pulse the PIO spends outside its counting
loops; added back to every interval.\"\"\"
PIO_BASES = (0x50200000, 0x50300000, 0x50400000)
PIO_RXF0 = 0x20
HALL_MAX_GAP_US = 60_000_000
\"\"\"Two edges further apart than this are a stop and a start, not a rate.\"\"\"
ZERO_FLOW_GPM = 0.01

DMA_COUNT = 0x0FFFFFFF if IS_RP2350 else 0x3FFFFFFF
\"\"\"Transfers per DMA arming. On the RP2350 bits 31:28 of the count are its
MODE field, so the count stays under 2^28: 27 hours of ADC samples at
2700 per second there, 4.6 days on the RP2040. A channel is re-armed
before it runs out. Transfers so far are DMA_COUNT less the count left.\"\"\"
DMA_REARM_BELOW = 100_000
ADC_RING_BYTES = 8192
\"\"\"4096 samples, 1.5 s at three channels.\"\"\"
HALL_RING_BYTES = 2048
\"\"\"512 edges, 2.7 s at 185 Hz.\"\"\"
HALL_RING_MARGIN = 16
\"\"\"Stamps a lapped read leaves alone: the DMA may write them meanwhile.\"\"\"


def _aligned_ring(nbytes):
    \"\"\"A buffer whose slice of nbytes starts on an nbytes boundary, as the
    DMA ring mode requires. Returns the buffer (keep it referenced), the
    slice and its address.\"\"\"
    raw = bytearray(2 * nbytes)
    base = uctypes.addressof(raw)
    offset = (-base) & (nbytes - 1)
    return raw, memoryview(raw)[offset:offset + nbytes], base + offset


@micropython.viper
def _channel_sum(ring, window) -> int:
    \"\"\"Sum of one channel's samples over a window.
    window: [first sample index, samples, stride, ring index mask].\"\"\"
    samples = ptr16(ring)
    w = ptr32(window)
    i = w[0]
    remaining = w[1]
    stride = w[2]
    mask = w[3]
    total = 0
    while remaining > 0:
        total += int(samples[i & mask])
        i += stride
        remaining -= 1
    return total


@micropython.viper
def _ct_sums(ring, window, table, sums):
    \"\"\"The CT window's sums, every sample centred on the bias:
    sums <- [sum d, sum d^2, sum d*cos, sum d*sin].
    window: [first sample index, samples, stride, ring index mask,
    samples per mains cycle, bias in counts]. table: the cosine then the
    sine of one mains cycle, scaled by DFT_TABLE_SCALE.\"\"\"
    samples = ptr16(ring)
    w = ptr32(window)
    t = ptr32(table)
    out = ptr32(sums)
    i = w[0]
    remaining = w[1]
    stride = w[2]
    mask = w[3]
    per_cycle = w[4]
    bias = w[5]
    total = 0
    squares = 0
    in_phase = 0
    quadrature = 0
    phase = 0
    while remaining > 0:
        d = int(samples[i & mask]) - bias
        total += d
        squares += d * d
        in_phase += d * int(t[phase])
        quadrature += d * int(t[per_cycle + phase])
        phase += 1
        if phase == per_cycle:
            phase = 0
        i += stride
        remaining -= 1
    out[0] = total
    out[1] = squares
    out[2] = in_phase
    out[3] = quadrature


@micropython.viper
def _edge_intervals(ring, state, result):
    \"\"\"The intervals between edges new since the last call. The timebase
    counts down, so an interval is the earlier timestamp less the later.
    state: [first new edge index, new edges, ring index mask, last
    timestamp, have a last timestamp, slip us, max gap us]; the last
    timestamp and its flag are carried across calls.
    result <- [intervals, their total us, the newest interval us].\"\"\"
    stamps = ptr32(ring)
    s = ptr32(state)
    out = ptr32(result)
    i = s[0]
    remaining = s[1]
    mask = s[2]
    last = uint(s[3])
    have_last = s[4]
    slip = s[5]
    max_gap = uint(s[6])
    count = 0
    total = 0
    newest = 0
    while remaining > 0:
        stamp = uint(stamps[i & mask])
        if have_last:
            gap = uint(last - stamp)
            if gap <= max_gap:
                newest = int(gap) + slip
                total += newest
                count += 1
        last = stamp
        have_last = 1
        i += 1
        remaining -= 1
    s[3] = int(last)
    s[4] = have_last
    out[0] = count
    out[1] = total
    out[2] = newest


@rp2.asm_pio()
def _hall_timestamps():
    # One accepted fall. X counts down once per pass: a microsecond clock.
    # Y counts the minimum width, loaded from OSR on entry to HIGH and LOW.
    #
    #   HIGH -- pin low --> HIGH          width restarts
    #     |
    #     | Y expired
    #     v
    #   ARMED -- pin high --> ARMED       waiting for the fall
    #     |
    #     | pin fell
    #     v
    #   LOW -- pin high --> ARMED         bounce; the fall did not hold
    #     |
    #     | Y expired
    #     v
    #   push X, then HIGH                 the next pulse qualifies again
    pull(block)
    mov(x, invert(null))
    label("high")
    mov(y, osr)
    label("high_wait")
    jmp(pin, "high_width")
    jmp(x_dec, "high")
    jmp("high")
    label("high_width")
    jmp(y_dec, "high_clock")
    jmp("armed")
    label("high_clock")
    jmp(x_dec, "high_wait")
    jmp("high_wait")
    label("armed")
    jmp(pin, "armed_clock")
    jmp("low")
    label("armed_clock")
    jmp(x_dec, "armed")[1]
    jmp("armed")
    label("low")
    mov(y, osr)
    label("low_wait")
    jmp(pin, "armed")
    jmp(y_dec, "low_clock")
    mov(isr, x)
    push(noblock)
    jmp("high")
    label("low_clock")
    jmp(x_dec, "low_wait")
    jmp("low_wait")


class HallCapture:
    \"\"\"Falling hall edges, timestamped in microseconds by a PIO state
    machine and copied by DMA into a ring of 32-bit stamps.\"\"\"

    def __init__(self, pin):
        self.raw, self.ring, self.ring_address = _aligned_ring(HALL_RING_BYTES)
        self.mask = HALL_RING_BYTES // 4 - 1
        self.state = rp2.StateMachine(HALL_STATE_MACHINE, _hall_timestamps, freq=HALL_SM_FREQ, jmp_pin=pin)
        self.dma = rp2.DMA()
        pio, sm = HALL_STATE_MACHINE // 4, HALL_STATE_MACHINE % 4
        self.fifo_address = PIO_BASES[pio] + PIO_RXF0 + 4 * sm
        self.ctrl = self.dma.pack_ctrl(
            size=2, inc_read=False, inc_write=True, ring_size=11, ring_sel=True, treq_sel=8 * pio + 4 + sm
        )
        self.intervals_state = array("i", [0, 0, self.mask, 0, 0, HALL_SLIP_US, HALL_MAX_GAP_US])
        self.result = array("i", [0, 0, 0])
        self.consumed = 0
        \"\"\"Edges written since arming that intervals() has read.\"\"\"

    def start(self):
        self.arm()
        self.state.put(HALL_MIN_WIDTH_US)
        self.state.active(1)

    def arm(self):
        \"\"\"(Re)start the DMA at the head of the ring. The PIO timebase runs
        on, so the last stamp still pairs with the next.\"\"\"
        self.dma.active(0)
        self.dma.config(read=self.fifo_address, write=self.ring_address, count=DMA_COUNT, ctrl=self.ctrl, trigger=True)
        self.consumed = 0

    def intervals(self):
        \"\"\"(new edges, intervals, their total us, the newest interval us)
        since the last call. More edges than the ring holds means the
        oldest were overwritten: the intervals come from the newest stamps
        only, unpaired with the last stamp read.\"\"\"
        if self.dma.count < DMA_REARM_BELOW:
            self.arm()
            return 0, 0, 0, 0
        written = DMA_COUNT - self.dma.count
        new_edges = written - self.consumed
        start = self.consumed
        readable = self.mask + 1 - HALL_RING_MARGIN
        if new_edges > readable:
            start = written - readable
            self.intervals_state[4] = 0
        self.intervals_state[0] = start
        self.intervals_state[1] = written - start
        _edge_intervals(self.ring, self.intervals_state, self.result)
        self.consumed = written
        return new_edges, self.result[0], self.result[1], self.result[2]


class AdcCapture:
    \"\"\"The ADC free-running in round-robin over `channels`, in order, at
    ADC_SAMPLES_PER_CHANNEL_S each, copied by DMA into a ring of 12-bit
    samples. A frame is one sample of each channel; the ring is handed
    out in blocks of ADC_BLOCK_FRAMES frames, each block once.\"\"\"

    def __init__(self, channels):
        self.channels = channels
        self.raw, self.ring, self.ring_address = _aligned_ring(ADC_RING_BYTES)
        self.mask = ADC_RING_BYTES // 2 - 1
        self.block_samples = ADC_BLOCK_FRAMES * len(channels)
        self.dma = rp2.DMA()
        self.ctrl = self.dma.pack_ctrl(
            size=1, inc_read=False, inc_write=True, ring_size=13, ring_sel=True, treq_sel=DREQ_ADC
        )
        self.overruns = 0
        self.consumed = 0
        \"\"\"Samples since arming handed out or skipped; always a frame
        start, so the channel of sample k is its position from here.\"\"\"

    def position(self, adc_input):
        \"\"\"Where the input's sample sits in a frame.\"\"\"
        return self.channels.index(adc_input)

    def start(self):
        # A soft reset leaves the ADC free-running. Stop it, and let a
        # conversion in flight finish before the drain: one landing after
        # it would shift every frame by a channel.
        machine.mem32[ADC_CS] = ADC_CS_EN
        for _ in range(ADC_READY_POLLS):
            if machine.mem32[ADC_CS] & ADC_CS_READY:
                break
        machine.mem32[ADC_FCS] = ADC_FCS_EN | ADC_FCS_UNDER_OVER
        for _ in range(ADC_FIFO_DEPTH):  # drain what an earlier run left
            if machine.mem32[ADC_FCS] & ADC_FCS_EMPTY:
                break
            machine.mem32[ADC_FIFO]
        machine.mem32[ADC_DIV] = (ADC_CLOCK_HZ * 256) // (ADC_SAMPLES_PER_CHANNEL_S * len(self.channels)) - 256
        machine.mem32[ADC_FCS] = ADC_FCS_THRESH_1 | ADC_FCS_DREQ_EN | ADC_FCS_EN
        self.dma.config(read=ADC_FIFO, write=self.ring_address, count=DMA_COUNT, ctrl=self.ctrl, trigger=True)
        rrobin = 0
        for adc_input in self.channels:
            rrobin |= 1 << adc_input
        machine.mem32[ADC_CS] = (
            (rrobin << ADC_CS_RROBIN_SHIFT)
            | (self.channels[0] << ADC_CS_AINSEL_SHIFT)
            | ADC_CS_START_MANY
            | ADC_CS_EN
        )
        # The round-robin converts AINSEL first, so sample 0 starts a frame.
        self.consumed = 0

    def stop(self):
        machine.mem32[ADC_CS] = ADC_CS_EN
        machine.mem32[ADC_FCS] = 0
        self.dma.active(0)

    def new_blocks(self):
        \"\"\"(first sample, blocks): the complete blocks since the last call,
        contiguous, the first sample counted from arming (the reductions
        mask it into the ring). Unread samples that no longer fit the ring
        beside a block being written are skipped whole frames at a time and
        counted in `overruns`.\"\"\"
        if self.dma.count < DMA_REARM_BELOW:
            self.stop()
            self.start()
            return 0, 0
        unread = DMA_COUNT - self.dma.count - self.consumed
        if unread > self.mask + 1 - self.block_samples:
            self.overruns += 1
            nch = len(self.channels)
            self.consumed += unread // nch * nch
            return 0, 0
        first = self.consumed
        blocks = max(unread, 0) // self.block_samples
        self.consumed += blocks * self.block_samples
        return first, blocks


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

class AsyncBtuMeter:
    '''
    The FTP Box's firmware (the Gw110 enclosure around a Gw101 board; the
    "btu" in its names is historical): flow, hot and cold water
    temperatures and a circulator's CT current, captured in hardware and
    measured once a second. Reports on change (async) and on the capture
    period (sync, 60 s by default). The three are independent sensor
    groups: self.read_flow, self.read_temps and self.read_ct come from the
    params answer, each with the group's settings behind it, and a fresh
    pico reads none of them until the scada says so. A box may be a
    remote CT alone.
    '''
    def __init__(self):
        # Unique ID
        pico_unique_id = ubinascii.hexlify(machine.unique_id()).decode()[-6:]
        self.hw_uid = f"pico_{pico_unique_id}"

        # Pins
        Pin(ADC0_PIN, Pin.IN)
        Pin(ADC1_PIN, Pin.IN)
        Pin(ADC2_PIN, Pin.IN)
        self.pulse_pin = machine.Pin(PULSE_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
        for adc_pin in (ADC0_PIN, ADC1_PIN, ADC2_PIN):
            machine.ADC(adc_pin)  # puts the pad in analog mode

        # Load configurations
        self.load_comms_config()
        try:
            with open(APP_CONFIG_FILE, "r") as f:
                app_config = ujson.load(f)
        except:
            app_config = {}
        self.load_app_config(app_config)
        self.reset_cause, self_reset_count = net.read_reset_cause()
        self.link = net.Link(self.wifi_or_ethernet, self.wifi_name, self.wifi_password, self_reset_count, country=self.country)
        self.http = net.HttpClient(self.base_url, self.link)
        self.heartbeat = net.Heartbeat(self.http, self.actor_node_name, self.hw_uid, self.reset_cause)

        # Capture
        self.hall = None
        self.adc = None
        self.adc_window = array("i", [0, ADC_BLOCK_FRAMES, 0, 0, 0, ADC_MID_COUNTS])
        self.ct_sums = array("i", [0, 0, 0, 0])
        self.dft_table = None
        self.last_rate_hz = 0.0
        self.last_edge_ms = None

        # Measurements
        self.gpm = None
        self.hz = None
        self.hot = None
        self.cold = None
        self.ct_fundamental_amps = None
        self.ct_plain_amps = None

        # Initialize last_sent values to force first send
        self.last_sent_gpm = -999
        self.data_hold = False
        \"\"\"A data post failed; no data post goes before the next
        heartbeat, so the failure count runs on the heartbeat's clock.\"\"\"
        self.last_sent_hot = -999
        self.last_sent_cold = -999
        self.last_sent_ct_fundamental_amps = -999
        self.last_sent_ct_plain_amps = -999

        # Timers
        self.last_sync_report_s = 0
        self.capture_offset_seconds = 0
        self.measure_timer = machine.Timer(-1)

        # main loop variables
        self.pending_async_check = False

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
        self.base_url = comms_config.get("BaseUrl", None)
        if self.wifi_or_ethernet=='wifi':
            if self.wifi_name is None:
                raise KeyError("WifiName not found in comms_config.json")
            if self.wifi_password is None:
                raise KeyError("WifiPassword not found in comms_config.json")
        elif self.wifi_or_ethernet=='ethernet':
            pass
        else:
            raise KeyError("WifiOrEthernet must exost amd be either 'wifi' or 'ethernet' in comms_config.json")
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
        # Flow, like the other two groups, is read once a params answer
        # says ReadFlow and names the channel. A config saved before
        # ReadFlow existed has no flag, so that pico boots with flow off
        # and the scada's answer at boot turns it on.
        self.read_flow = app_config.get("ReadFlow", False) and "FlowChannelName" in app_config
        flow = app_config if self.read_flow else {}
        self.flow_channel_name = flow.get("FlowChannelName")
        self.send_hz = flow.get("SendHz", False)
        self.gallons_per_pulse = flow.get("GallonsPerPulse", DEFAULT_GALLONS_PER_PULSE)
        self.async_capture_delta_gpm_x_100 = flow.get("AsyncCaptureDeltaGpmX100", DEFAULT_ASYNC_CAPTURE_DELTA_GPM_X_100)
        # A pico is flow-only until a params answer says ReadTemps and names
        # both thermistor channels: a reading needs a channel to go to.
        self.read_temps = app_config.get("ReadTemps", False) and all(k in app_config for k in TEMP_KEYS)
        self.hot_channel_name = app_config.get("HotChannelName") if self.read_temps else None
        self.cold_channel_name = app_config.get("ColdChannelName") if self.read_temps else None
        # Likewise the CT: read only once a params answer says ReadCt, and
        # then with every CT setting the answer carries; none has a default.
        self.read_ct = app_config.get("ReadCt", False) and all(k in app_config for k in CT_KEYS)
        ct = app_config if self.read_ct else {}
        self.ct_fundamental_channel_name = ct.get("CtFundamentalChannelName")
        self.ct_plain_channel_name = ct.get("CtPlainChannelName")
        self.ct_device_type = ct.get("CtDeviceType")
        self.mains_hz = ct.get("MainsHz")
        self.ct_ratio = ct.get("CtRatio")
        self.ct_primary_turns = ct.get("CtPrimaryTurns")
        self.ct_burden_ohms = ct.get("CtBurdenOhms")
        self.ct_gain_x1000 = ct.get("CtGainX1000")
        self.async_capture_delta_ct_micro_amps = ct.get("AsyncCaptureDeltaCtMicroAmps")
        self.thermistor_beta = app_config.get("ThermistorBeta", DEFAULT_THERMISTOR_BETA)
        self.capture_period_s = app_config.get("CapturePeriodS", DEFAULT_CAPTURE_PERIOD_S)
        self.async_capture_delta_celsius_x_100 = app_config.get("AsyncCaptureDeltaCelsiusX100", DEFAULT_ASYNC_CAPTURE_DELTA_CELSIUS_X_100)

    def save_app_config(self, config_dict):
        try:
            _atomic_write(APP_CONFIG_FILE, ujson.dumps(config_dict).encode())
        except Exception as e:
            print(f"Error saving app config: {e}")

    def current_async_btu_params(self):
        params = {
            "HwUid": self.hw_uid,
            "ActorNodeName": self.actor_node_name,
            "ReadFlow": self.read_flow,
            "ReadTemps": self.read_temps,
            "ReadCt": self.read_ct,
            "CapturePeriodS": self.capture_period_s,
            "PicoBoardVariant": self.pico_board_variant,
            "MicropythonVersion": os.uname().release,
            "FirmwareCommit": FIRMWARE_COMMIT,
            "MacAddress": self.link.mac_address(),
            "TypeName": "async.btu.params",
            "Version": "120"
        }
        if self.read_flow:
            params["FlowChannelName"] = self.flow_channel_name
            params["SendHz"] = self.send_hz
            params["GallonsPerPulse"] = self.gallons_per_pulse
            params["AsyncCaptureDeltaGpmX100"] = self.async_capture_delta_gpm_x_100
        if self.read_ct:
            params["CtFundamentalChannelName"] = self.ct_fundamental_channel_name
            params["CtPlainChannelName"] = self.ct_plain_channel_name
            params["CtDeviceType"] = self.ct_device_type
            params["MainsHz"] = self.mains_hz
            params["CtRatio"] = self.ct_ratio
            params["CtPrimaryTurns"] = self.ct_primary_turns
            params["CtBurdenOhms"] = self.ct_burden_ohms
            params["CtGainX1000"] = self.ct_gain_x1000
            params["AsyncCaptureDeltaCtMicroAmps"] = self.async_capture_delta_ct_micro_amps
        if self.read_temps:
            params["HotChannelName"] = self.hot_channel_name
            params["ColdChannelName"] = self.cold_channel_name
            params["ThermistorBeta"] = self.thermistor_beta
            params["AsyncCaptureDeltaCelsiusX100"] = self.async_capture_delta_celsius_x_100
        return params

    def update_app_config(self, late=False):
        current = self.current_async_btu_params()
        status, updated_config = self.http.post(
            f"/{self.actor_node_name}/async-btu-params",
            current,
            mode=1
        )
        if status != 200 or not updated_config:
            return False

        PARAM_KEYS = (
            "ActorNodeName",
            "ReadFlow",
            "ReadTemps",
            "ReadCt",
            "CapturePeriodS",
        ) + FLOW_KEYS + TEMPERATURE_KEYS + CT_KEYS

        changed = any(
            k in updated_config and updated_config[k] != current.get(k)
            for k in PARAM_KEYS
        )

        if not changed:
            return True

        new_config = {
            k: updated_config.get(k, current.get(k))
            for k in PARAM_KEYS
        }
        if not new_config["ReadFlow"]:
            for k in FLOW_KEYS:
                new_config.pop(k, None)
        if not new_config["ReadTemps"]:
            for k in TEMPERATURE_KEYS:
                new_config.pop(k, None)
        if not new_config["ReadCt"]:
            for k in CT_KEYS:
                new_config.pop(k, None)
        for k in [k for k, v in new_config.items() if v is None]:
            del new_config[k]

        self.save_app_config(new_config)
        if late:
            net.self_reset(count_it=False)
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
            net.self_reset(count_it=False)
        except Exception as e:
            print("Code update failed:", e)


    # ---------------------------------
    # Measurements
    # ---------------------------------

    def celsius_from_volts(self, volts):
        '''Beta-formula temperature of a thermistor mean, or None when the
        read is a fault: within THERMISTOR_RAIL_MARGIN_V of either rail (an
        open or a short) or outside what water in a pipe can be.'''
        if volts <= THERMISTOR_RAIL_MARGIN_V or volts >= ADC_REF_V - THERMISTOR_RAIL_MARGIN_V:
            return None
        r_therm = 1 / ((ADC_REF_V / volts - 1) / R_FIXED_KOHMS)
        thermistor_beta = self.thermistor_beta
        if thermistor_beta is None or thermistor_beta == 0:
            thermistor_beta = DEFAULT_THERMISTOR_BETA
        celsius = 1 / ((1 / THERMISTOR_T0) + (math.log(r_therm / THERMISTOR_R0_KOHMS) / thermistor_beta)) - 273
        if celsius < MIN_PLAUSIBLE_C or celsius > MAX_PLAUSIBLE_C:
            return None
        return celsius

    def adc_channels(self):
        \"\"\"The ADC inputs the round-robin covers, in input order.\"\"\"
        channels = []
        if self.read_temps:
            channels += [HOT_ADC, COLD_ADC]
        if self.read_ct:
            channels.append(CT_ADC)
        return channels

    def start_capture(self):
        if self.read_flow:
            self.hall = HallCapture(self.pulse_pin)
            self.hall.start()
        channels = self.adc_channels()
        if channels:
            self.adc = AdcCapture(channels)
            self.adc.start()
        if self.read_ct:
            per_cycle = ADC_SAMPLES_PER_CHANNEL_S // self.mains_hz
            self.dft_table = array(
                "i",
                [round(DFT_TABLE_SCALE * math.cos(2 * math.pi * k / per_cycle)) for k in range(per_cycle)]
                + [round(DFT_TABLE_SCALE * math.sin(2 * math.pi * k / per_cycle)) for k in range(per_cycle)],
            )

    def measure(self, timer):
        \"\"\"Timer callback, once a second: reduce what the capture hardware
        gathered since the last call. A failure is printed and the next
        second runs as usual.\"\"\"
        # Raised out of a scheduled callback, an exception surfaces inside
        # whatever the main loop was running, where a bare except can hide it.
        try:
            if self.hall is not None:
                self.measure_flow()
            if self.adc is not None:
                self.measure_adc()
        except Exception as e:
            print(f"measure failed: {e!r}")
            print_exception(e)
        self.pending_async_check = True

    def measure_flow(self):
        \"\"\"Flow from the intervals between this second's edges. Between
        edges the rate is at most one pulse over the time since the last
        edge, so a stopping flow sinks to zero rather than holding.\"\"\"
        now_ms = utime.ticks_ms()
        new_edges, intervals, total_us, newest_us = self.hall.intervals()
        if intervals > 0:
            hz = intervals * 1_000_000 / total_us
            self.last_rate_hz = 1_000_000 / newest_us
            self.last_edge_ms = now_ms
        elif new_edges > 0:
            # A first edge after a stop: no interval to time yet.
            hz = 0.0
            self.last_rate_hz = 0.0
            self.last_edge_ms = now_ms
        elif self.last_edge_ms is not None:
            age_s = utime.ticks_diff(now_ms, self.last_edge_ms) / 1000
            hz = min(self.last_rate_hz, 1 / age_s) if age_s > 0 else self.last_rate_hz
        else:
            hz = 0.0
        gpm = hz * self.gallons_per_pulse * 60
        if gpm < ZERO_FLOW_GPM:
            gpm = 0.0
            hz = 0.0
        self.gpm = gpm
        self.hz = hz

    def measure_adc(self):
        \"\"\"Temperatures and CT currents from this second's complete blocks.\"\"\"
        first, blocks = self.adc.new_blocks()
        if blocks == 0:
            # An overrun or a re-arm: no reading this second, rather than
            # last second's posted again as current.
            self.hot = self.cold = None
            self.ct_fundamental_amps = self.ct_plain_amps = None
            return
        self.adc_window[2] = len(self.adc.channels)
        self.adc_window[3] = self.adc.mask
        if self.read_temps:
            self.hot = self.celsius_from_volts(self.adc_mean_volts(HOT_ADC, first, blocks))
            self.cold = self.celsius_from_volts(self.adc_mean_volts(COLD_ADC, first, blocks))
        if self.read_ct:
            self.measure_ct(first, blocks)

    def adc_mean_volts(self, adc_input, first, blocks):
        \"\"\"The input's mean over the blocks, in volts.\"\"\"
        window = self.adc_window
        position = self.adc.position(adc_input)
        total = 0
        for b in range(blocks):
            window[0] = first + b * self.adc.block_samples + position
            total += _channel_sum(self.adc.ring, window)
        return total / (blocks * ADC_BLOCK_FRAMES) * ADC_VOLTS_PER_COUNT

    def measure_ct(self, first, blocks):
        \"\"\"The CT's fundamental and plain RMS in primary amps. Each block
        holds whole mains cycles; the second's value is the RMS over its
        blocks. A CT mean off the mid-rail bias is a broken capture and
        leaves both readings None.\"\"\"
        window = self.adc_window
        window[4] = ADC_SAMPLES_PER_CHANNEL_S // self.mains_hz
        position = self.adc.position(CT_ADC)
        bias_sum = 0
        fundamental_sq = 0.0
        plain_sq = 0.0
        n = ADC_BLOCK_FRAMES
        for b in range(blocks):
            window[0] = first + b * self.adc.block_samples + position
            _ct_sums(self.adc.ring, window, self.dft_table, self.ct_sums)
            total, squares, in_phase, quadrature = self.ct_sums
            bias_sum += total
            mean = total / n
            plain_sq += max(squares / n - mean * mean, 0.0)
            # Single-bin DFT over whole cycles: the fundamental's amplitude
            # is 2|X|/N; its RMS is that over sqrt(2).
            amplitude = 2 * math.sqrt(in_phase * in_phase + quadrature * quadrature) / (n * DFT_TABLE_SCALE)
            fundamental_sq += amplitude * amplitude / 2
        bias_volts = (ADC_MID_COUNTS + bias_sum / (blocks * n)) * ADC_VOLTS_PER_COUNT
        if abs(bias_volts - ADC_REF_V / 2) > CT_BIAS_TOLERANCE_V:
            print(f"CT channel mean {bias_volts:.3f} V is off the bias; no CT reading")
            self.ct_fundamental_amps = None
            self.ct_plain_amps = None
            return
        amps_per_count = (
            ADC_VOLTS_PER_COUNT * self.ct_ratio / (self.ct_burden_ohms * self.ct_primary_turns)
            * self.ct_gain_x1000 / 1000
        )
        self.ct_fundamental_amps = math.sqrt(fundamental_sq / blocks) * amps_per_count
        self.ct_plain_amps = math.sqrt(plain_sq / blocks) * amps_per_count

    # ---------------------------------
    # Posting data
    # ---------------------------------

    def report(self):
        if self.data_hold:
            return
        now_s = utime.time()
        time_since_sync = now_s  - self.last_sync_report_s
        send_sync = time_since_sync >= self.capture_period_s

        flow_val = self.gpm
        flow_unit = "GpmTimes100"
        if self.send_hz:
            flow_val = self.hz
            flow_unit = "HzTimes100"
        if send_sync:
            about_nodes = []
            measurements = []
            units = []

            if flow_val is not None:
                about_nodes.append(self.flow_channel_name)
                measurements.append(round(flow_val * 100))
                units.append(flow_unit)

            if self.hot is not None:
                about_nodes.append(self.hot_channel_name)
                measurements.append(round(self.hot * 100))
                units.append("CelsiusTimes100")

            if self.cold is not None:
                about_nodes.append(self.cold_channel_name)
                measurements.append(round(self.cold * 100))
                units.append("CelsiusTimes100")

            if self.read_ct and self.ct_fundamental_amps is not None:
                about_nodes.append(self.ct_fundamental_channel_name)
                measurements.append(round(self.ct_fundamental_amps * 1_000_000))
                units.append("CurrentRmsMicroAmps")
                about_nodes.append(self.ct_plain_channel_name)
                measurements.append(round(self.ct_plain_amps * 1_000_000))
                units.append("CurrentRmsMicroAmps")

            if about_nodes:
                print(f"SYNC SEND → {about_nodes} {measurements}")
                self.post_btu_data(about_nodes, measurements, units)
                self.last_sync_report_s = now_s
        else:
            about_nodes = []
            measurements = []
            units = []
            if flow_val is None and self.hot is None and self.cold is None and self.ct_fundamental_amps is None:
                print(f"Skipping async - missing data: flow: {flow_val}{flow_unit}, hot={self.hot}, cold={self.cold}, ct={self.ct_fundamental_amps}")
                return
            if flow_val is not None and self.gpm is not None:
                if 100 * abs(self.gpm - self.last_sent_gpm) > self.async_capture_delta_gpm_x_100:
                    about_nodes.append(self.flow_channel_name)
                    measurements.append(round(flow_val * 100))
                    units.append(flow_unit)
                    print(f"Flow changed: {self.last_sent_gpm:.3f} -> {self.gpm:.3f} GPM")

            if self.hot is not None:
                if 100 * abs(self.hot - self.last_sent_hot) > self.async_capture_delta_celsius_x_100:
                    about_nodes.append(self.hot_channel_name)
                    measurements.append(round(self.hot * 100)) # Send as centi-Celsius
                    units.append("CelsiusTimes100")
                    print(f"hot temp changed: {self.last_sent_hot:.3f} -> {self.hot:.3f} deg C")

            if self.cold is not None:
                if 100 * abs(self.cold - self.last_sent_cold) > self.async_capture_delta_celsius_x_100:
                    about_nodes.append(self.cold_channel_name)
                    measurements.append(round(self.cold * 100)) # Send as centi-Celsius
                    units.append("CelsiusTimes100")
                    print(f"cold temp changed: {self.last_sent_cold:.3f} -> {self.cold:.3f} deg C")

            if self.read_ct and self.ct_fundamental_amps is not None:
                delta_amps = self.async_capture_delta_ct_micro_amps / 1_000_000
                if (abs(self.ct_fundamental_amps - self.last_sent_ct_fundamental_amps) > delta_amps
                        or abs(self.ct_plain_amps - self.last_sent_ct_plain_amps) > delta_amps):
                    about_nodes.append(self.ct_fundamental_channel_name)
                    measurements.append(round(self.ct_fundamental_amps * 1_000_000))
                    units.append("CurrentRmsMicroAmps")
                    about_nodes.append(self.ct_plain_channel_name)
                    measurements.append(round(self.ct_plain_amps * 1_000_000))
                    units.append("CurrentRmsMicroAmps")
                    print(f"CT changed: {self.last_sent_ct_fundamental_amps:.3f} -> {self.ct_fundamental_amps:.3f} A fundamental")

            if about_nodes:
                self.post_btu_data(about_nodes, measurements, units)

    def post_btu_data(self, about_nodes, measurements, units):
        payload = {
                "HwUid": self.hw_uid,
                "ChannelNameList": about_nodes,
                "MeasurementList": measurements,
                "UnitList": units,
                "TypeName": "multichannel.snapshot",
                "Version": "000"
            }
        status = self.http.post_fire_and_forget(
            f"/{self.actor_node_name}/multichannel-snapshot",
            payload
        )
        if status != 200:
            self.data_hold = True
            return False

        if self.flow_channel_name in about_nodes:
            self.last_sent_gpm = self.gpm
        if self.hot_channel_name in about_nodes:
            self.last_sent_hot = self.hot
        if self.cold_channel_name in about_nodes:
            self.last_sent_cold = self.cold
        if self.read_ct and self.ct_fundamental_channel_name in about_nodes:
            self.last_sent_ct_fundamental_amps = self.ct_fundamental_amps
            self.last_sent_ct_plain_amps = self.ct_plain_amps
        return True

    def start_timers(self):
        self.start_capture()
        self.measure_timer.init(
            period=1000,
            mode=machine.Timer.PERIODIC,
            callback=self.measure
        )

    def main_loop(self):
        try:
            offset = round(self.capture_offset_seconds)
            if offset > 1:
                offset -= 1
            self.last_sync_report_s = utime.time() + offset - self.capture_period_s
        except Exception as e:
            self.last_sync_report_s = utime.time()
        while True:
            self.loop_once()
            utime.sleep_ms(1)

    def loop_once(self):
        \"\"\"One pass of the main loop: the heartbeat, the link's recovery
        step, the data posts and the params retry, every network call
        from here and never from a timer callback.\"\"\"
        if self.heartbeat.send_if_due():
            self.data_hold = False
        self.link.recover(self.heartbeat.uptime_s())
        if self.pending_async_check:
            self.report()
            self.pending_async_check = False
        if (not self.params_answered
                and self.link.is_up()
                and (utime.time() - self.last_params_try > PARAMS_RETRY_S
                     or self.link.rebuilds != self.rebuilds_at_params_try)):
            self.last_params_try = utime.time()
            self.rebuilds_at_params_try = self.link.rebuilds
            self.params_answered = self.update_app_config(late=True)

    def boot(self):
        \"\"\"Join the LAN, say we are alive, then the two boot posts.\"\"\"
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
        self.start_timers()
        self.report()

    def start(self):
        self.boot()
        self.main_loop()


if __name__ == "__main__":
    b = AsyncBtuMeter()
    b.start()

    """
    with open('main.py', 'w') as file:
        file.write(main_code)


# *************************
# 2/3 - APP_CONFIG PROVISION
# *************************

# -------------------------
# Tank module
# -------------------------

def determine_pico_board_variant(wifi_or_ethernet):
    machine_str = os.uname().machine
    print(f"os.uname().machine = {machine_str!r}")
    if "RP2350" in machine_str:
        return "PicoWiznetEth2350"
    elif machine_str=="Raspberry Pi Pico W with RP2040":
        return "PicoRaspberryWifi2040"
    elif machine_str=="W5500-EVB-Pico with RP2040":
        return "PicoWiznetEth2040"
    return "Unknown"


def provision_tank_module():
    """Configure tank module app_config.json"""
    # Get tank name
    while True:
        tank_name = input("Tank Name: 'buffer', 'tank1', 'tank2', 'tank3': ")
        if tank_name in {'buffer', 'tank1', 'tank2', 'tank3'}:
            break
        print("Invalid tank name")

    config = {
            "ActorNodeName": tank_name,
        }

    # Save config
    with open("app_config.json", "w") as f:
        ujson.dump(config, f)

    return tank_name


# -------------------------
# BTU meter
# -------------------------

def provision_btu_meter():
    """Configure BTU meter app_config"""
    while True:
        btu_name = input("BTU Name: 'dist-btu', 'store-btu', 'primary-btu', 'sieg-btu': ")
        if btu_name in {'primary-btu', 'store-btu', 'dist-btu', 'sieg-btu'}:
            break
        print("Invalid BTU name")

    config = {
        "ActorNodeName": btu_name,
    }

    # Save config
    with open("app_config.json", "w") as f:
        ujson.dump(config, f)

    return btu_name


# *************************
# 3/3 - MAIN CODE
# *************************

if __name__ == "__main__":

    # Get hardware ID
    pico_unique_id = ubinascii.hexlify(machine.unique_id()).decode()[-6:]
    hw_uid = f"pico_{pico_unique_id}"
    print(f"\nThis Pico's unique hardware ID is {hw_uid}.")

    # -------------------------
    # Write boot.py
    # -------------------------

    bootpy_code = """import os

if 'main_update.py' in os.listdir():
    
    if 'main_previous.py' in os.listdir():
        os.remove('main_previous.py')

    if 'main.py' in os.listdir():
        os.rename('main.py', 'main_previous.py')

    os.rename('main_update.py', 'main.py')

elif 'main_revert.py' in os.listdir():

    if 'main.py' in os.listdir():
        os.remove('main.py')

    os.rename('main_revert.py', 'main.py')
    """

    with open('boot.py', 'w') as file:
        file.write(bootpy_code)
    print(f"Wrote 'boot.py' on the Pico.")
    
    print(f"\n{'-'*40}\n[1/3] Success! Found hardware ID and wrote 'boot.py'.\n{'-'*40}\n")

    # -------------------------
    # Write comms_config.json
    # -------------------------

    have_wifi_or_ethernet = False
    while not have_wifi_or_ethernet:
        transport_choice = input("Does this Pico use WiFi (enter 'w') or Ethernet (enter 'e'): ")
        if transport_choice not in {'w', 'e'}:
            print("Invalid entry. Please enter either 'w' or 'e'.")
        else:
            have_wifi_or_ethernet = True

    if transport_choice == 'w':
        wifi_or_ethernet = 'wifi'
        while True:
            country = input("Two-letter country code of this site (e.g. US, GB): ").strip().upper()
            if len(country) == 2 and country.isalpha():
                break
            print("Please enter a two-letter code such as US or GB.")
        network.country(country)
        wlan = network.WLAN(network.STA_IF)
        wlan.active(True)
        wlan.disconnect()
        while wlan.isconnected():
            utime.sleep(0.1)

        while not wlan.isconnected():
            wifi_name = input("Enter wifi name (leave blank for 'GridWorks'): ")
            if wifi_name == "":
                wifi_name = "GridWorks"
            wifi_pass = input("Enter wifi password: ")
            wlan.disconnect()
            while wlan.isconnected():
                utime.sleep(0.1)
            time_waiting_connection = 0
            wlan.connect(wifi_name, wifi_pass)
            while not wlan.isconnected():
                if time_waiting_connection>0 and time_waiting_connection%2==0:
                    print(f"Trying to connect ({int(time_waiting_connection/2)}/5)...")
                utime.sleep(0.5)
                time_waiting_connection += 0.5
                if time_waiting_connection > 10:
                    print("Failed to connect to wifi, please try again.\n")
                    break
        print(f"Connected to wifi '{wifi_name}'.\n")

    elif transport_choice == 'e':
        wifi_or_ethernet = 'ethernet'
        nic = network.WIZNET5K()
        for attempt in range(3):
            try:
                nic.active(True)
                break
            except Exception as e:
                print(f"Retrying NIC activation due to: {e}")
                utime.sleep(0.5)
        if not nic.isconnected():
            print("Connecting to Ethernet...")
            nic.ifconfig('dhcp')
            timeout = 10
            start = utime.time()
            while not nic.isconnected():
                if utime.time() - start > timeout:
                    raise RuntimeError("Failed to connect to Ethernet (timeout)")
                utime.sleep(0.5)
        print("Connected to Ethernet")

    pico_board_variant = determine_pico_board_variant(wifi_or_ethernet)
    print(f"PicoBoardVariant = {pico_board_variant}")

    # Connect to API

    connected_to_api = False
    while not connected_to_api:

        ip_address = input("Enter IP address (return for default): ").strip()
        if ip_address == '':
            ip_address = PRIMARY_SCADA_IP

        base_url = f"http://{ip_address}:8000"

        url = base_url + "/new-pico"
        payload = {
            "HwUid": hw_uid,
            "TypeName": "new.pico",
            "Version": "100"
        }
        headers = {"Content-Type": "application/json"}
        json_payload = ujson.dumps(payload)
        try:
            response = urequests.post(url, data=json_payload, headers=headers)
            if response.status_code == 200:
                connected_to_api = True
            else:
                print(f"Connected to the API, but it returned a status code {response.status_code}, indicating an issue.")
            response.close()
        except Exception as e:
            print(f"There was an error connecting to the API: {e}. Please check the hostname and try again.")

    print(f"Connected to the API hosted at '{base_url}'.")

    # Write the parameters to comms_config.json
    if wifi_or_ethernet == 'wifi':
        comms_config_content = {
            "WifiOrEthernet": 'wifi',
            "WifiName": wifi_name,
            "WifiPassword": wifi_pass,
            "Country": country,
            "PicoBoardVariant": pico_board_variant,
            "BaseUrl": base_url,
        }
    elif wifi_or_ethernet == 'ethernet':
        comms_config_content = {
            "WifiOrEthernet": 'ethernet',
            "PicoBoardVariant": pico_board_variant,
            "BaseUrl": base_url,
        }
    with open('comms_config.json', 'w') as file:
        ujson.dump(comms_config_content, file)

    print(f"\n{'-'*40}\n[2/3] Success! Wrote 'comms_config.json' on the Pico.\n{'-'*40}\n")

    # -------------------------
    # Write app_config.json and main code
    # -------------------------
    while True:
        device_type = input("Is this Pico associated to a TankModule3 (enter '0') or an AsyncBtuMeter (enter '1'): ")
        if device_type in {'0', '1'}:
            break
        print('Please enter 0 or 1.')

    if device_type == '0':
        actor_name = provision_tank_module()
        print("This is a tank module")
        write_net_py()
        write_tank_module_3_main()
    elif device_type == '1':
        actor_name = provision_btu_meter()
        print("This is a BTU meter.")
        write_net_py()
        write_btu_meter_main()

    print(f"\n{'-'*40}\n[3/3] Success! Wrote 'main.py' on the Pico.\n{'-'*40}\n")

    print("The Pico is set up. It is now ready to use.")