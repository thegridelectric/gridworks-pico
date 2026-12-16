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
FIRMWARE_COMMIT = "unstamped"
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
