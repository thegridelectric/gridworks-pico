"""scripts/provision.py: the files it writes and the arguments it takes.
The mpremote calls themselves need a pico; they run on the bench."""

import ast
from pathlib import Path

import pytest

from scripts import provision

REPO = Path(__file__).resolve().parent.parent


def test_board_variants_match_the_on_pico_provisioner():
    assert provision.board_variant("Raspberry Pi Pico W with RP2040") == (
        "PicoRaspberryWifi2040"
    )
    assert provision.board_variant("W5500-EVB-Pico with RP2040") == (
        "PicoWiznetEth2040"
    )
    assert provision.board_variant("W5500-EVB-Pico2 with RP2350") == (
        "PicoWiznetEth2350"
    )
    assert provision.board_variant("Raspberry Pi Pico with RP2040") == "Unknown"


def test_a_wifi_comms_config_carries_the_network():
    config = provision.comms_config(
        "wifi",
        "GridWorks",
        "secret",
        "GB",
        "PicoRaspberryWifi2040",
        "http://10.0.0.2:8000",
    )
    assert config == {
        "WifiOrEthernet": "wifi",
        "PicoBoardVariant": "PicoRaspberryWifi2040",
        "BaseUrl": "http://10.0.0.2:8000",
        "WifiName": "GridWorks",
        "WifiPassword": "secret",
        "Country": "GB",
    }


def test_an_ethernet_comms_config_has_no_wifi_fields():
    config = provision.comms_config(
        "ethernet", None, None, None, "PicoWiznetEth2040", "http://10.0.0.2:8000"
    )
    assert not {"WifiName", "WifiPassword", "Country"} & set(config)


def test_a_wifi_comms_config_without_a_password_is_refused():
    with pytest.raises(ValueError):
        provision.comms_config("wifi", "GridWorks", None, "GB", "Unknown", "http://x")


def test_main_is_stamped_and_net_is_the_source():
    commit = "9f4c1d2e7a8b0c3d5e6f70819a2b3c4d5e6f7081"
    files = provision.firmware_files("btu", commit)
    assert set(files) == {"net.py", "main.py"}
    assert f'FIRMWARE_COMMIT = "{commit}"' in files["main.py"]
    assert "class AsyncBtuMeter" in files["main.py"]
    assert files["net.py"] == (REPO / "net.py").read_text()


def test_the_pico_side_code_compiles():
    for code in (
        provision.PROBE,
        provision.NEW_PICO,
        provision.REMOVE_OLD.format(names=provision.OLD_FILES),
        provision.gen.BOOT_PY,
    ):
        ast.parse(code)


def test_the_probe_output_is_read():
    pico, has_urequests = provision.parse_probe(
        "HW_UID pico_3a202a\nMACHINE Raspberry Pi Pico W with RP2040\n"
        "RELEASE 1.29.0\nUREQUESTS no\n"
    )
    assert pico == provision.Pico(
        "pico_3a202a", "Raspberry Pi Pico W with RP2040", "1.29.0"
    )
    assert has_urequests is False


@pytest.mark.parametrize(
    "argv",
    [
        ["btu", "tank1", "--link", "ethernet", "--base-url", "http://x"],
        ["btu", "primary-btu", "--link", "wifi", "--base-url", "http://x"],
        ["btu", "primary-btu", "--link", "ethernet"],
        ["btu", "primary-btu", "--base-url", "http://x"],
        ["btu", "primary-btu", "--link", "wifi", "--wifi-name", "w", "--base-url", "x"],
        [
            "btu",
            "primary-btu",
            "--link",
            "wifi",
            "--wifi-name",
            "w",
            "--country",
            "GBR",
            "--base-url",
            "x",
        ],
    ],
    ids=[
        "actor-of-the-other-kind",
        "wifi-without-a-name",
        "no-base-url",
        "no-link",
        "wifi-without-a-country",
        "country-not-two-letters",
    ],
)
def test_bad_arguments_are_refused(argv):
    with pytest.raises(SystemExit):
        provision.parse_args(argv)


def test_good_arguments_parse():
    args = provision.parse_args(
        [
            "btu",
            "primary-btu",
            "--link",
            "wifi",
            "--wifi-name",
            "GridWorks",
            "--country",
            "gb",
            "--base-url",
            "http://192.168.2.200:8000",
        ]
    )
    assert (args.kind, args.actor, args.device) == ("btu", "primary-btu", "auto")
    assert args.country == "GB"


def test_a_comms_config_file_fills_what_the_flags_leave_out(tmp_path):
    comms = tmp_path / "comms_config.json"
    comms.write_text(
        '{"WifiOrEthernet": "wifi", "WifiName": "GridWorks", "WifiPassword":'
        ' "secret", "Country": "US", "BaseUrl": "http://192.168.2.200:8000",'
        ' "PicoBoardVariant": "PicoWiznetEth2040"}'
    )
    args = provision.parse_args(
        ["btu", "primary-btu", "--comms-config", str(comms), "--base-url", "http://b"]
    )
    assert (args.link, args.wifi_name, args.wifi_password) == (
        "wifi",
        "GridWorks",
        "secret",
    )
    assert args.country == "US"
    assert args.base_url == "http://b", "a flag overrides the file"


def test_an_unreadable_comms_config_is_refused(tmp_path):
    with pytest.raises(SystemExit):
        provision.parse_args(
            ["btu", "primary-btu", "--comms-config", str(tmp_path / "missing.json")]
        )
