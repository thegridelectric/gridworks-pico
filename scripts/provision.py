"""Provision a pico over USB with mpremote: the same files the on-pico
provisioner writes (boot.py, comms_config.json, app_config.json, net.py
and main.py), stamped with this checkout's commit, and the same proof
that the pico can reach its API (a `new.pico` post from the pico itself).

    uv run python scripts/provision.py btu primary-btu \\
        --link wifi --wifi-name GridWorks --country US --base-url http://192.168.2.200:8000

Or take the link, WiFi and API from a local comms_config.json, flags
overriding it:

    uv run python scripts/provision.py btu primary-btu --comms-config comms_config.json

The WiFi password comes from that file, else GW_WIFI_PASSWORD, else a
prompt; it is never an argument, so it stays out of the process list and
shell history. The
pico is found with `mpremote connect auto` unless --device names it.
"""

import argparse
import getpass
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import provisioner_generator as gen  # noqa: E402

ACTORS = {
    "tank": ("buffer", "tank1", "tank2", "tank3"),
    "btu": ("primary-btu", "store-btu", "dist-btu", "sieg-btu"),
}
MAINS = {
    "tank": "tank_module/tank_module_3_main.py",
    "btu": "btu_meter/async_btu_main.py",
}
OLD_FILES = (
    "boot.py",
    "app_config.json",
    "comms_config.json",
    "main.py",
    "main_previous.py",
    "main_update.py",
    "main_revert.py",
    "net.py",
)
"""Everything an earlier provision or code update leaves behind."""
PASSWORD_ENV = "GW_WIFI_PASSWORD"


class Pico(NamedTuple):
    """What the pico says about itself before it is provisioned."""

    hw_uid: str
    machine: str
    """os.uname().machine, from which the board variant is named."""
    micropython: str


PROBE = """
import machine, os, ubinascii
print("HW_UID pico_" + ubinascii.hexlify(machine.unique_id()).decode()[-6:])
print("MACHINE " + os.uname().machine)
print("RELEASE " + os.uname().release)
try:
    import urequests
    print("UREQUESTS yes")
except ImportError:
    print("UREQUESTS no")
"""

REMOVE_OLD = """
import os
for name in {names!r}:
    if name in os.listdir():
        os.remove(name)
"""

NEW_PICO = """
import machine, net, ubinascii, ujson
with open("comms_config.json") as f:
    comms = ujson.load(f)
link = net.Link(
    comms["WifiOrEthernet"], comms.get("WifiName"), comms.get("WifiPassword"),
    country=comms.get("Country"),
)
try:
    link.connect()
except Exception as e:
    status = link.nic.status() if comms["WifiOrEthernet"] == "wifi" else None
    print("NEW_PICO no-link " + repr(e) + " (nic status " + str(status) + ")")
else:
    hw_uid = "pico_" + ubinascii.hexlify(machine.unique_id()).decode()[-6:]
    answer, _ = net.HttpClient(comms["BaseUrl"], link).post(
        "/new-pico", {"HwUid": hw_uid, "TypeName": "new.pico", "Version": "100"}
    )
    print("NEW_PICO " + str(answer))
"""
"""Joins the link comms_config.json names with the firmware's own net.Link
and posts `new.pico`, as the on-pico provisioner does before it writes
main.py: the join that passes here is the one the firmware runs."""


def board_variant(machine: str) -> str:
    """The pico.board.variant value for os.uname().machine, as the
    on-pico provisioner names it."""
    if "RP2350" in machine:
        return "PicoWiznetEth2350"
    if machine == "Raspberry Pi Pico W with RP2040":
        return "PicoRaspberryWifi2040"
    if machine == "W5500-EVB-Pico with RP2040":
        return "PicoWiznetEth2040"
    return "Unknown"


def comms_config(
    link: str,
    wifi_name: str | None,
    wifi_password: str | None,
    country: str | None,
    variant: str,
    base_url: str,
) -> dict:
    """comms_config.json, keyed as the firmware reads it."""
    config = {"WifiOrEthernet": link, "PicoBoardVariant": variant, "BaseUrl": base_url}
    if link == "wifi":
        if not wifi_name or not wifi_password or not country:
            raise ValueError("a wifi pico needs the wifi name, password and country")
        config |= {
            "WifiName": wifi_name,
            "WifiPassword": wifi_password,
            "Country": country,
        }
    return config


def firmware_files(kind: str, commit: str) -> dict[str, str]:
    """net.py and main.py, main stamped with the commit."""
    return {
        "net.py": (REPO / "net.py").read_text(),
        "main.py": gen.stamp((REPO / MAINS[kind]).read_text(), commit),
    }


def parse_probe(output: str) -> tuple[Pico, bool]:
    """The pico and whether it imports urequests, from PROBE's output."""
    fields: dict[str, str] = {}
    for line in output.splitlines():
        key, _, value = line.partition(" ")
        fields[key] = value
    pico = Pico(fields["HW_UID"], fields["MACHINE"], fields["RELEASE"])
    return pico, fields["UREQUESTS"] == "yes"


class Mpremote:
    """mpremote against one pico; every call fails loudly."""

    def __init__(self, device: str) -> None:
        self.device = device

    def run(self, *args: str) -> str:
        result = subprocess.run(
            ["mpremote", "connect", self.device, *args],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"mpremote {' '.join(args[:2])} failed: {result.stderr.strip()}"
            )
        return result.stdout

    def exec(self, code: str) -> str:
        return self.run("exec", code)

    def put(self, files: dict[str, str]) -> None:
        """Copy each {pico name: text} onto the pico. The local copies live
        in a private temporary directory removed on the way out."""
        with tempfile.TemporaryDirectory() as tmp:
            args: list[str] = []
            for name, text in files.items():
                local = Path(tmp) / name
                local.write_text(text)
                args += ["cp", str(local), f":{name}", "+"]
            self.run(*args[:-1])


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("kind", choices=sorted(ACTORS))
    parser.add_argument("actor", help="the actor node name the pico reports as")
    parser.add_argument(
        "--comms-config",
        type=Path,
        help="a comms_config.json to take the link, WiFi name and password and"
        " BaseUrl from; the flags below override it, and the board variant is"
        " always read from the pico",
    )
    parser.add_argument("--link", choices=("wifi", "ethernet"))
    parser.add_argument("--wifi-name")
    parser.add_argument(
        "--country",
        help="the site's two-letter country code (US, GB, ...), which sets the WiFi"
        " channels the radio may use",
    )
    parser.add_argument(
        "--base-url", help="the API the pico posts to, e.g. http://192.168.2.200:8000"
    )
    parser.add_argument("--device", default="auto", help="mpremote connect target")
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="provision firmware sources that differ from HEAD (stamped -dirty)",
    )
    parser.add_argument(
        "--skip-api-check", action="store_true", help="do not post new.pico first"
    )
    args = parser.parse_args(argv)
    args.wifi_password = None
    if args.comms_config is not None:
        try:
            config = json.loads(args.comms_config.read_text())
        except (OSError, ValueError) as e:
            parser.error(f"cannot read {args.comms_config}: {e}")
        args.link = args.link or config.get("WifiOrEthernet")
        args.wifi_name = args.wifi_name or config.get("WifiName")
        args.country = args.country or config.get("Country")
        args.base_url = args.base_url or config.get("BaseUrl")
        args.wifi_password = config.get("WifiPassword")
    if args.link not in ("wifi", "ethernet"):
        parser.error("the link (--link, or WifiOrEthernet) must be wifi or ethernet")
    if not args.base_url:
        parser.error("the API (--base-url, or BaseUrl) is required")
    if args.actor not in ACTORS[args.kind]:
        parser.error(f"{args.kind} actor must be one of {', '.join(ACTORS[args.kind])}")
    if args.link == "wifi" and not args.wifi_name:
        parser.error("--link wifi needs --wifi-name")
    if args.link == "wifi":
        if not args.country:
            parser.error("--link wifi needs --country (or Country in the file)")
        args.country = args.country.upper()
        if len(args.country) != 2 or not args.country.isalpha():
            parser.error(f"--country must be a two-letter code, not {args.country!r}")
    return args


def provision(args: argparse.Namespace) -> None:
    commit = gen.firmware_commit()
    if commit.endswith("-dirty") and not args.allow_dirty:
        raise SystemExit(
            f"firmware sources differ from HEAD ({commit}); commit them, "
            "or pass --allow-dirty for a bench pico"
        )
    password = None
    if args.link == "wifi":
        password = (
            args.wifi_password
            or os.environ.get(PASSWORD_ENV)
            or getpass.getpass(f"WiFi password for {args.wifi_name}: ")
        )

    pico_usb = Mpremote(args.device)
    pico, has_urequests = parse_probe(pico_usb.exec(PROBE))
    variant = board_variant(pico.machine)
    print(f"{pico.hw_uid}: {pico.machine}, MicroPython {pico.micropython} -> {variant}")
    if not has_urequests:
        print("installing requests and urequests from micropython-lib")
        pico_usb.run("mip", "install", "requests", "urequests")

    files = firmware_files(args.kind, commit)
    pico_usb.exec(REMOVE_OLD.format(names=OLD_FILES))
    pico_usb.put(
        {
            "boot.py": gen.BOOT_PY,
            "net.py": files.pop("net.py"),
            "comms_config.json": json.dumps(
                comms_config(
                    args.link,
                    args.wifi_name,
                    password,
                    args.country,
                    variant,
                    args.base_url,
                )
            ),
        }
    )
    print("[1/3] wrote boot.py, net.py and comms_config.json")

    if not args.skip_api_check:
        answer = pico_usb.exec(NEW_PICO).strip().splitlines()[-1]
        if answer != "NEW_PICO 200":
            raise SystemExit(
                f"the pico could not post new.pico to {args.base_url} ({answer}); "
                "it has no main.py, so it stays idle until provisioned again"
            )
        print(f"[2/3] the pico reached {args.base_url} and posted new.pico")

    files["app_config.json"] = json.dumps({"ActorNodeName": args.actor})
    pico_usb.put(files)
    pico_usb.run("reset")
    print(f"[3/3] wrote app_config.json and main.py at {commit}; reset")
    print(f"{pico.hw_uid} is a {args.kind} pico reporting as {args.actor}.")


if __name__ == "__main__":
    os.chdir(REPO)
    provision(parse_args(sys.argv[1:]))
