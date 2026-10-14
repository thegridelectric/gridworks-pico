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

    def __init__(self, kind, wifi_name=None, wifi_password=None, self_reset_count=0):
        self.kind = kind
        self.wifi_name = wifi_name
        self.wifi_password = wifi_password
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
        if self.nic is None:
            self.nic = network.WLAN(network.STA_IF)
        attempt = 0
        while not self.nic.isconnected():
            attempt += 1
            self.nic.active(False)
            self.nic.active(True)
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
        return self.http.post_fire_and_forget(
            f"/{self.actor_node_name}/pico-heartbeat",
            {
                "HwUid": self.hw_uid,
                "UptimeS": self.uptime_s(),
                "ResetCause": self.reset_cause,
                "TypeName": "pico.heartbeat",
                "Version": "000",
            },
        )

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
FIRMWARE_COMMIT = "4771c6e7cb0b3eb6c4c61f7e2da17b84b956ee4a-dirty"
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
        self.link = net.Link(self.wifi_or_ethernet, self.wifi_name, self.wifi_password, self_reset_count)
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
DEFAULT_ASYNC_CAPTURE_DELTA_CT_VOLTS_X_100 = 20
DEFAULT_THERMISTOR_BETA = 3977

# Pin numbers
PULSE_PIN = 22
ADC0_PIN = 26 # Hot Temp
ADC1_PIN = 27 # Cold Temp
ADC2_PIN = 28 # Current Transformer

# Other constants
SAMPLES = 1000
NUM_SAMPLE_AVERAGES = 1
PARAMS_RETRY_S = 30
FIRMWARE_COMMIT = "4771c6e7cb0b3eb6c4c61f7e2da17b84b956ee4a-dirty"
\"\"\"Stamped by provisioner_generator.py with the commit the build is generated from.\"\"\"
TEMPERATURE_KEYS = ("HotChannelName", "ColdChannelName", "ThermistorBeta", "AsyncCaptureDeltaCelsiusX100")
\"\"\"Present in app_config.json and the params post iff ReadTemps.\"\"\"
ADC_REF_V = 3.3
R_FIXED_KOHMS = 5.6
THERMISTOR_R0_KOHMS = 10
THERMISTOR_T0 = 298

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

class AsyncBtuMeter:
    '''
    BTU meter with coordinated measure of flow, temp and pump power.
    Designed for async reporting on change for all 3 and also
    synchronous reporting happening at a default of 60 seconds
    Flow meter expected range: 15-150 Hz (67ms - 6.7ms periods)
    Jitter threshold: > 400 Hz (< 2.5ms period) indicates physical bounce
    self.read_ct is True iff CtNodeName is not None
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
        self.adc_hot = machine.ADC(ADC0_PIN)
        self.adc_cold = machine.ADC(ADC1_PIN)
        self.adc_ct = machine.ADC(ADC2_PIN)

        # Load configurations
        self.load_comms_config()
        try:
            with open(APP_CONFIG_FILE, "r") as f:
                app_config = ujson.load(f)
        except:
            app_config = {}
        self.load_app_config(app_config)
        self.reset_cause, self_reset_count = net.read_reset_cause()
        self.link = net.Link(self.wifi_or_ethernet, self.wifi_name, self.wifi_password, self_reset_count)
        self.http = net.HttpClient(self.base_url, self.link)
        self.heartbeat = net.Heartbeat(self.http, self.actor_node_name, self.hw_uid, self.reset_cause)

        # Flow measurement state
        self._tick_count = 0 # Only modified by pulse_callback (ISR)
        self.ready_for_new_measurement = True
        self.measurement_start_ms = None  # this signals no flow
        self.completed_elapsed_ms = None
        self.completed_tick_count = 0
        self.flow_data_ready = False # set True by pulse_callback, False by flow_timer 

        # Measurements
        self.gpm = None
        self.hz = None
        self.hot = None
        self.cold = None
        self.pump_ct_voltage = None

        # Initialize last_sent values to force first send
        self.last_sent_gpm = -999
        self.data_hold = False
        \"\"\"A data post failed; no data post goes before the next
        heartbeat, so the failure count runs on the heartbeat's clock.\"\"\"
        self.last_sent_hot = -999
        self.last_sent_cold = -999
        self.last_sent_pump_ct_voltage = -999

        # Timers
        self.last_sync_report_s = 0
        self.capture_offset_seconds = 0 
        self.temp_timer = machine.Timer(-1)
        self.flow_timer = machine.Timer(-1)

        # main loop variables
        self.last_flow_calc_ms = None
        self.pending_async_check = False

        # Debt tracking for disruption recovery
        self.period_us_3 = None
        self.period_us_2 = None
        self.period_us_1 = None
        self.period_us_0 = None
        self.disruption_recovery = 0
        self.double_debt_us = 0
        self.avg_double = 20000
        self.last_pulse_us = None
        self.toss_measurement = False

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
        prefix = self.actor_node_name.replace("-btu", "")
        self.flow_channel_name = app_config.get("FlowChannelName", f"{prefix}-flow")
        # A pico is flow-only until a params answer says ReadTemps; the
        # temperature names exist only then.
        self.read_temps = app_config.get("ReadTemps", False)
        self.hot_channel_name = app_config.get("HotChannelName") if self.read_temps else None
        self.cold_channel_name = app_config.get("ColdChannelName") if self.read_temps else None
        self.ct_channel_name = app_config.get("CtChannelName", None)
        self.send_hz = app_config.get("SendHz", False)
        self.read_ct_voltage = self.ct_channel_name is not None
        self.thermistor_beta = app_config.get("ThermistorBeta", DEFAULT_THERMISTOR_BETA)
        self.capture_period_s = app_config.get("CapturePeriodS", DEFAULT_CAPTURE_PERIOD_S)
        self.gallons_per_pulse = app_config.get("GallonsPerPulse", DEFAULT_GALLONS_PER_PULSE)
        self.async_capture_delta_gpm_x_100 = app_config.get("AsyncCaptureDeltaGpmX100", DEFAULT_ASYNC_CAPTURE_DELTA_GPM_X_100)
        self.async_capture_delta_celsius_x_100 = app_config.get("AsyncCaptureDeltaCelsiusX100", DEFAULT_ASYNC_CAPTURE_DELTA_CELSIUS_X_100)
        self.async_capture_delta_ct_volts_x_100 = app_config.get("AsyncCaptureDeltaCtVoltsX100", DEFAULT_ASYNC_CAPTURE_DELTA_CT_VOLTS_X_100)

    def save_app_config(self, config_dict):
        try:
            _atomic_write(APP_CONFIG_FILE, ujson.dumps(config_dict).encode())
        except Exception as e:
            print(f"Error saving app config: {e}")

    def current_async_btu_params(self):
        params = {
            "HwUid": self.hw_uid,
            "ActorNodeName": self.actor_node_name,
            "FlowChannelName": self.flow_channel_name,
            "SendHz": self.send_hz,
            "ReadCtVoltage": self.read_ct_voltage,
            "ReadTemps": self.read_temps,
            "CapturePeriodS": self.capture_period_s,
            "GallonsPerPulse": self.gallons_per_pulse,
            "AsyncCaptureDeltaGpmX100": self.async_capture_delta_gpm_x_100,
            "AsyncCaptureDeltaCtVoltsX100": self.async_capture_delta_ct_volts_x_100,
            "PicoBoardVariant": self.pico_board_variant,
            "MicropythonVersion": os.uname().release,
            "FirmwareCommit": FIRMWARE_COMMIT,
            "MacAddress": self.link.mac_address(),
            "TypeName": "async.btu.params",
            "Version": "110"
        }
        if self.read_ct_voltage:
            params["CtChannelName"] = self.ct_channel_name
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
            "FlowChannelName",
            "SendHz",
            "ReadTemps",
            "HotChannelName",
            "ColdChannelName",
            "CtChannelName",
            "ThermistorBeta",
            "CapturePeriodS",
            "GallonsPerPulse",
            "AsyncCaptureDeltaGpmX100",
            "AsyncCaptureDeltaCelsiusX100",
            "AsyncCaptureDeltaCtVoltsX100",
        )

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
        if not new_config["ReadTemps"]:
            for k in TEMPERATURE_KEYS:
                new_config.pop(k, None)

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
        #  Uses Beta formula with THERMISTOR_BETA of 3977
        # TODO: consider adding thermistor_beta to app_config?
        if volts <= 0.001 or volts >= 3.299:
            return None
        # Use Beta Formula
        r_therm = 1 / ((ADC_REF_V / volts - 1) / R_FIXED_KOHMS)
        thermistor_beta = self.thermistor_beta
        if thermistor_beta is None or thermistor_beta == 0:
            thermistor_beta = DEFAULT_THERMISTOR_BETA
        return 1 / ((1 / THERMISTOR_T0) + (math.log(r_therm / THERMISTOR_R0_KOHMS) / thermistor_beta)) - 273

    def measure_temp(self, adc_channel, n_samples=100):
        # Measure voltage in microvolts (for temp) Takes ~1.7ms for 100 samples.
        try:
            reading_sum = 0
            for _ in range(n_samples):
                reading_sum += adc_channel.read_u16()
            avg_reading = reading_sum / n_samples
            avg_voltage =  avg_reading * ADC_REF_V / 65535
            # print(f"avg voltage is {avg_voltage}")
            return self.celsius_from_volts(avg_voltage)
        except Exception as e:
            print(f"Temp measurement failed: {e}")
            return None

    def measure_ct_voltage(self):
        #Sample the current transformer (CT) ADC channel.
        #
        #Collects 200 successive ADC readings as quickly as possible,
        #timestamping each sample. A typical loop iteration takes ~95 µs
        #without explicit delays, so 200 samples span ~19 ms. This
        #comfortably covers at least one full 60 Hz AC cycle
        #(period ≈ 16.7 ms).

        # Notes:
        #    - At 60 Hz, 200 samples correspond to ~83 µs/sample if perfectly
        #    distributed; in practice this function achieves ~95 µs/sample.
        #    - The function reduces the collected data to just the peak ADC
        #    value and its first timestamp.
        if not self.read_ct_voltage:
            return
        try:
            readings = []
            while len(readings) < 200:
                readings.append(self.adc_ct.read_u16())
            
            max_reading = max(readings)
            max_voltage = (max_reading * 3.3 / 65535)
            return max_voltage
        except Exception as e:
            print(f"CT measurement failed: {e}")
            return None

    def pulse_callback(self, pin):
        # Flow pulse interrupt handler. Implements debt tracking to handle
        # timing disruptions where pulses queue up during CPU-intensive operations.
        #
        # Debt mechanism: When a disruption causes a LONG period followed by
        # SHORT catch-up pulses, we track the "debt" (missed time) and adjust
        # the final measurement accordingly.
        #
        # Also we delay the start if there is active debt
        now_ms = utime.ticks_ms()
        now_us = utime.ticks_us()

        # Update period history
        if not self.last_pulse_us:
            self.last_pulse_us = now_us
        else:
            # Shift history
            self.period_us_3 = self.period_us_2
            self.period_us_2 = self.period_us_1
            self.period_us_1 = self.period_us_0
            self.period_us_0 = now_us - self.last_pulse_us

            self.last_pulse_us = now_us
            if self.toss_measurement:
                return

            # Handle jitter and/or the LONG/SHORT/SHORT..
            if (self.double_debt_us == 0 and 
                self.period_us_1 and self.period_us_2 and self.period_us_3):

                if self.disruption_recovery > 0:
                    self.disruption_recovery -= 1

                else:
                    # Average (times 2 to avoid float)
                    avg_double = self.period_us_3 + self.period_us_2

                    # Check if current period is SHORT (>1ms shorter than expected)
                    if avg_double - 2 * self.period_us_0 > 2000:
                        # print(f"SHORT TICK: {self.period_us_0}, tick count {self._tick_count}")
                        debt_floor_double = avg_double - 2 * self.period_us_0

                        # Check if previous period was LONG enough to create multi-tick debt
                        if 2 * self.period_us_1 > avg_double + debt_floor_double + 500:
                            # Multi-tick debt detected
                            double_debt_us = 2 * self.period_us_1 - avg_double
                            self.avg_double = avg_double
                            self.disruption_recovery = 2 # Skip next 2 pattern checks 

                            # Bail if 4 catch-up ticks at ~1000us each can recover: 4*avg_double - 8000
                            max_recoverable = min(4 * avg_double - 8000, 800_000)
                            if double_debt_us > max_recoverable:
                                self.toss_measurement = True
                                self.double_debt_us = 0
                            else:
                                # set ready_for_new_measurement flag to trigger a reset
                                # IF _tick_count happens to be 0. This is so that the LONG
                                # is included along with the shorts....
                                self.double_debt_us = double_debt_us
                                if self._tick_count == 0:
                                    # print(f"RESET - should trigger new tick 0 after debt clears")
                                    self.flow_data_ready = False
                                    self.ready_for_new_measurement = True

                        # "bookend" debt detected - clears immediately
                        elif 2 * self.period_us_1 > avg_double + 500:
                            self.disruption_recovery = 1
                            # ... unless the long tick happened before 0
                            if self._tick_count == 0:
                                self.flow_data_ready = False
                                self.ready_for_new_measurement = True

                        elif self.period_us_0 < 2500: # < 2.5ms = > 400 Hz
                            # JITTER! Physical switch bounce/oscillation - don't count it
                            # print(f"JITTER detected: {self.period_us_0} us with no preceding long")
                            return

            elif self.double_debt_us > 0:
                # paying off debt
                # print("PAYING OFF DEBT")
                payoff = self.avg_double - 2 * self.period_us_0
                if payoff > 1000:
                    new_debt = self.double_debt_us - payoff
                    if new_debt < 1000:
                        self.double_debt_us = 0
                    else:
                        self.double_debt_us = new_debt
                else:
                    if self.double_debt_us > 1000:
                        self.toss_measurement = True
                        self.double_debt_us = 0
                        return
                    else:
                        self.double_debt_us = 0
                        self.avg_double = None

        # Handle start of a new measurement period
        if self.ready_for_new_measurement:
            if self.double_debt_us > 0: # still working off debt ... delay
                return

            # Start measurement cycle debt-free
            self.measurement_start_ms = now_ms
            self._tick_count = 0
            self.ready_for_new_measurement = False
            return

        # Normal case!
        if self.measurement_start_ms is not None:
            self._tick_count += 1
            elapsed_ms = now_ms - self.measurement_start_ms

            # Don't overwrite if not processed yet
            if elapsed_ms >= 800 and not self.flow_data_ready:

                self.completed_tick_count = self._tick_count
                self.completed_elapsed_ms = elapsed_ms
                self.flow_data_ready = True

    def adjust_for_debt(self):
        if self.avg_double is None or self.avg_double == 0:
            return
        if self.double_debt_us > 0:
            # Calculate how many ticks were compressed into catch-up bursts
            debt_ticks = int( (self.double_debt_us // self.avg_double) + 0.5) # round
            adjusted_tick_count = self.completed_tick_count + debt_ticks
            adjusted_elapsed_ms = self.completed_elapsed_ms + (self.double_debt_us // 2000)

            self.completed_tick_count = adjusted_tick_count
            self.completed_elapsed_ms = adjusted_elapsed_ms

            # Clear debt since we've accounted for it
            self.double_debt_us = 0

    def calculate_flow(self):
        # Calculate gpm, unless self.send_hz in which case calculate hz
        if self.completed_elapsed_ms is None or self.completed_elapsed_ms == 0:
            return

        elapsed_s = self.completed_elapsed_ms / 1000.0
        self.hz = self.completed_tick_count / elapsed_s

        gallons = self.completed_tick_count * self.gallons_per_pulse
        minutes = elapsed_s / 60.0
        self.gpm = gallons / minutes if minutes > 0 else 0.0

    def measure_temps_and_ct(self, timer):
        # Timer callback: Runs at t=850ms, 1850ms, 2850ms...
        # Intentionally offset from flow measurement window (0-800ms)
        # to avoid interference with pulse counting
        #
        # blocks for 3.5 ms, 3.5 ms, then 20 ms

        # print(f"Measuring temps and CT at tick {self._tick_count}")
        if self.read_temps:
            self.hot = self.measure_temp(self.adc_hot) # ~3.5 ms
            self.cold = self.measure_temp(self.adc_cold) # ~ 3.5 ms

        if self.read_ct_voltage:
            self.pump_ct_voltage = self.measure_ct_voltage() # ~ 20 ms

    def reset_flow_measurement(self):
        # resets all flow measurement state for next cycle
        self.flow_data_ready = False
        self.measurement_start_ms = None
        self.ready_for_new_measurement = True
        # Let main loop know its time send an async report ...
        self.pending_async_check = True
        self.disruption_recovery = 0

    def manage_flow(self, timer):
        if self.toss_measurement:
            # print("Tossing corrupted measurement")
            self.toss_measurement = False
            # NOT updating gpm with corrupted measurement
            self.reset_flow_measurement()
            return

        # No ticks this last second <-> measurement_start_ms is None
        if self.measurement_start_ms is None:
            self.gpm = 0
            if self.send_hz:
                self.hz = 0
            self.completed_tick_count = 0
            self.completed_elapsed_ms = 1000
            self.reset_flow_measurement()
            return

        # active measurement, but haven't gotten all our ticks
        if not self.flow_data_ready:
            self.completed_tick_count = self._tick_count
            self.completed_elapsed_ms = utime.ticks_ms() - self.measurement_start_ms

        # Calculate gpm (either from ISR data or from what we captured above)
        self.adjust_for_debt()
        self.calculate_flow()

        # ready for new measurement
        self.reset_flow_measurement()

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

            if self.read_ct_voltage and self.pump_ct_voltage is not None:
                about_nodes.append(self.ct_channel_name)
                measurements.append(round(self.pump_ct_voltage * 100))
                units.append("VoltsTimes100")

            if about_nodes:
                print(f"SYNC SEND → {about_nodes} {measurements}")
                self.post_btu_data(about_nodes, measurements, units)
                self.last_sync_report_s = now_s
        else:
            about_nodes = []
            measurements = []
            units = []
            if flow_val is None and self.hot is None and self.cold is None:
                print(f"Skipping async - missing data: flow: {flow_val}{flow_unit}, hot={self.hot}, cold={self.cold}")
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
            
            if self.read_ct_voltage and self.pump_ct_voltage is not None:
                if 100 * abs(self.pump_ct_voltage - self.last_sent_pump_ct_voltage) > self.async_capture_delta_ct_volts_x_100:
                    about_nodes.append(self.ct_channel_name)
                    measurements.append(round(self.pump_ct_voltage * 100)) # Send as centi-volts
                    units.append("VoltsTimes100")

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
        if self.read_ct_voltage and self.ct_channel_name in about_nodes:
            self.last_sent_pump_ct_voltage = self.pump_ct_voltage
        return True

    def start_timers(self):
        self.pulse_pin.irq(trigger=machine.Pin.IRQ_FALLING, handler=self.pulse_callback)

        utime.sleep_ms(850)
        self.temp_timer.init(
            period=1000, # every second
            mode=machine.Timer.PERIODIC,
            callback=self.measure_temps_and_ct
        )

        utime.sleep_ms(150)
        self.flow_timer.init(
            period=1000, 
            mode=machine.Timer.PERIODIC,
            callback=self.manage_flow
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
            # Give pulse callback the chance to cleanly catch its first
            # timestamp. Slowest ~ 15 Hz / 67 ms
            utime.sleep_ms(100)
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