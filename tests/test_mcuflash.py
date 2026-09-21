import os

import attr
import pytest

from labgrid.driver.mcuflashdriver import (
    LinkServerDriver,
    MCUFlashImage,
    PyOCDFlashDriver,
    _parse_images,
)
from labgrid.resource.remote import NetworkUSBDebugger
from labgrid.resource.udev import USBDebugger
from labgrid.strategy import MCUStrategy


def test_parse_images_list_of_dicts():
    images = _parse_images([
        {"addr": "0x10000000", "image": "mcuboot"},
        {"addr": "0x10014000", "image": "signed_app"},
    ])
    assert images == [
        MCUFlashImage(addr="0x10000000", image="mcuboot"),
        MCUFlashImage(addr="0x10014000", image="signed_app"),
    ]


def test_parse_images_mapping_and_tuples():
    assert _parse_images({"0x10000000": "mcuboot"}) == [
        MCUFlashImage(addr="0x10000000", image="mcuboot")
    ]
    assert _parse_images([("0x10014000", "signed_app")]) == [
        MCUFlashImage(addr="0x10014000", image="signed_app")
    ]


def test_parse_images_empty():
    assert _parse_images(None) == []


def test_parse_images_invalid():
    with pytest.raises(ValueError):
        _parse_images([42])


def test_linkserver_driver_create(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947", images=[
        {"addr": "0x10000000", "image": "mcuboot"},
        {"addr": "0x10014000", "image": "signed_app"},
    ])
    assert isinstance(d, LinkServerDriver)
    assert d.tool == "LinkServer"
    # the two step MCUboot flow keeps its order
    assert [i.addr for i in d.images] == ["0x10000000", "0x10014000"]


def test_linkserver_mcxn_command_layout(target):
    """MR-MCXN-T1: LinkServer flash MCXN947 load --addr <addr> <file>"""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")
    assert d._load_args("0x10000000", "mcuboot.bin") == [
        "flash", "MCXN947", "load", "--addr", "0x10000000", "mcuboot.bin",
    ]
    assert d._load_args("0x10014000", "zephyr.signed.bin") == [
        "flash", "MCXN947", "load", "--addr", "0x10014000", "zephyr.signed.bin",
    ]
    assert d._reset_args() == ["flash", "MCXN947", "reset"]


def test_linkserver_tropic_command_layout(target):
    """MR-VMU-Tropic uses the same tool with the RT1064 device name."""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MIMXRT1064xxxxA:EVK-MIMXRT1064")
    assert d._load_args("0x70000000", "nxp_mr-tropic_bootloader.bin") == [
        "flash", "MIMXRT1064xxxxA:EVK-MIMXRT1064", "load",
        "--addr", "0x70000000", "nxp_mr-tropic_bootloader.bin",
    ]
    assert d._common_args() + ["erase"] == [
        "flash", "MIMXRT1064xxxxA:EVK-MIMXRT1064", "erase",
    ]


def test_linkserver_probe_index(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947", probe_index=2)
    # LinkServer needs the option before DEVICE, and '#' marks an index
    assert d._load_args("0x0", "a.bin")[:4] == ["flash", "--probe", "#2", "MCXN947"]


def test_pyocd_driver_create(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm7_mx25um")
    assert isinstance(d, PyOCDFlashDriver)
    assert d.tool == "pyocd"


def test_pyocd_navq95_command_layout(target):
    """MR-NavQ95 Cortex-M:
    pyocd flash -t mimx95_cm7_mx25um --base-address 0x28020000 <file> -f 10m
    """
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(
        target, name=None, device="mimx95_cm7_mx25um", frequency="10m"
    )
    assert d._load_args("0x28020000", "nxp_imx95_default.mcuboot.bin") == [
        "flash", "-t", "mimx95_cm7_mx25um",
        "--base-address", "0x28020000", "nxp_imx95_default.mcuboot.bin",
        "-f", "10m",
    ]
    assert d._reset_args() == ["reset", "-t", "mimx95_cm7_mx25um"]


def test_pyocd_without_frequency(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm33_mx25um")
    args = d._load_args("0x28020000", "a.bin")
    assert "-f" not in args
    assert args[:3] == ["flash", "-t", "mimx95_cm33_mx25um"]


def test_pyocd_probe_uid(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm7_mx25um", probe_uid="abc123")
    assert d._target_args() == ["-t", "mimx95_cm7_mx25um", "-u", "abc123"]


# --- selecting one probe out of several attached ones ---


def test_network_debugger_carries_usb_serial():
    """The remote resource must carry the serial, or remote probe selection
    would be impossible."""
    assert "usb_serial" in {f.name for f in attr.fields(NetworkUSBDebugger)}


def test_exporter_propagates_usb_serial():
    """The exporter must export the serial for USBDebugger resources."""
    from labgrid.remote.exporter import exports, USBDebuggerExport

    assert exports["USBDebugger"] is USBDebuggerExport


def test_linkserver_selects_probe_from_resource(target):
    """With two MCU-Links attached, the bound resource's serial picks one."""
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=2, path="1-2",
        vendor_id=0x1fc9, model_id=0x0143, usb_serial="MCULINK-AAA",
    )
    r.avail = True
    d = LinkServerDriver(target, name=None, device="MCXN947")
    assert d._get_probe_serial() == "MCULINK-AAA"
    assert d._common_args() == ["flash", "--probe", "MCULINK-AAA", "MCXN947"]
    # and it must reach the actual flash command
    assert d._load_args("0x10014000", "zephyr.signed.bin") == [
        "flash", "--probe", "MCULINK-AAA", "MCXN947",
        "load", "--addr", "0x10014000", "zephyr.signed.bin",
    ]


def test_linkserver_explicit_probe_serial_overrides_resource(target):
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=2, path="1-2",
        vendor_id=0x1fc9, model_id=0x0143, usb_serial="MCULINK-AAA",
    )
    r.avail = True
    d = LinkServerDriver(
        target, name=None, device="MCXN947", probe_serial="MCULINK-BBB"
    )
    assert d._common_args() == ["flash", "--probe", "MCULINK-BBB", "MCXN947"]


def test_linkserver_probe_index_wins_over_serial(target):
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=2, path="1-2",
        vendor_id=0x1fc9, model_id=0x0143, usb_serial="MCULINK-AAA",
    )
    r.avail = True
    d = LinkServerDriver(target, name=None, device="MCXN947", probe_index=1)
    assert d._common_args() == ["flash", "--probe", "#1", "MCXN947"]


def test_linkserver_without_serial_omits_probe(target):
    """A local resource with no serial must not emit an empty --probe."""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")
    assert d._get_probe_serial() is None
    assert d._common_args() == ["flash", "MCXN947"]


def test_pyocd_selects_probe_from_resource(target):
    """A J-Link and an MCU-Link on one host are told apart by uid."""
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=3, path="1-3",
        vendor_id=0x1366, model_id=0x0101, usb_serial="JLINK-000123",
    )
    r.avail = True
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm7_mx25um")
    assert d._target_args() == ["-t", "mimx95_cm7_mx25um", "-u", "JLINK-000123"]


def test_pyocd_probe_uid_overrides_resource(target):
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=3, path="1-3",
        vendor_id=0x1366, model_id=0x0101, usb_serial="JLINK-000123",
    )
    r.avail = True
    d = PyOCDFlashDriver(
        target, name=None, device="mimx95_cm7_mx25um", probe_uid="JLINK-999"
    )
    assert d._target_args() == ["-t", "mimx95_cm7_mx25um", "-u", "JLINK-999"]


def test_two_probes_produce_distinct_commands():
    """Two boards on one exporter must produce different probe selections."""
    from labgrid import Target

    cmds = []
    for serial in ("MCULINK-AAA", "MCULINK-BBB"):
        t = Target(f"t-{serial}")
        r = NetworkUSBDebugger(
            t, name=None, host="exporter", busnum=1, devnum=2, path="1-2",
            vendor_id=0x1fc9, model_id=0x0143, usb_serial=serial,
        )
        r.avail = True
        d = LinkServerDriver(t, name=None, device="MCXN947")
        cmds.append(d._common_args())

    assert cmds[0] != cmds[1]
    assert cmds[0] == ["flash", "--probe", "MCULINK-AAA", "MCXN947"]
    assert cmds[1] == ["flash", "--probe", "MCULINK-BBB", "MCXN947"]


def test_pyocd_retries(target):
    """NOR writes are flaky, so the driver retries the command."""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm7_mx25um", retries=2)

    calls = []

    def fake_run(args):
        calls.append(args)
        if len(calls) < 3:
            raise RuntimeError("flash init timed out")

    d._run = fake_run
    d._run_with_retries(["flash"])
    assert len(calls) == 3


def test_pyocd_retries_exhausted(target):
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None, device="mimx95_cm7_mx25um", retries=1)

    def always_fail(args):
        raise RuntimeError("flash init timed out")

    d._run = always_fail
    with pytest.raises(RuntimeError):
        d._run_with_retries(["flash"])


def test_mcu_strategy_bindings():
    # the strategy must accept either probe driver as its flasher
    assert MCUStrategy.bindings["flasher"] == {"LinkServerDriver", "PyOCDFlashDriver"}
    # there is no PowerProtocol: these boards have no switchable supply
    assert "power" not in MCUStrategy.bindings


def test_missing_device_raises_clear_error(target):
    """A driver without 'device' must not emit 'flash None'.

    Regression test: device defaults to None and used to land in the command
    line, so LinkServer was invoked as 'flash None' and the log formatting then
    crashed with a TypeError before the real problem was reported.
    """
    from labgrid.driver.exception import ExecutionError

    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None)          # no device
    with pytest.raises(ExecutionError) as excinfo:
        d._common_args()
    assert "no device configured" in str(excinfo.value)
    assert "MCXN947" in str(excinfo.value)           # names a concrete example


def test_missing_device_raises_clear_error_pyocd(target):
    from labgrid.driver.exception import ExecutionError

    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = PyOCDFlashDriver(target, name=None)          # no device
    with pytest.raises(ExecutionError) as excinfo:
        d._target_args()
    assert "no device configured" in str(excinfo.value)


def test_run_rejects_none_in_command(target):
    """_run must refuse incomplete commands instead of raising TypeError."""
    from labgrid.driver.exception import ExecutionError

    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")
    with pytest.raises(ExecutionError) as excinfo:
        d._run(["flash", None, "load"])
    assert "incomplete command" in str(excinfo.value)


def test_usbdebugger_accepts_jlink_and_mculink():
    """Both probe families must be in the VID/PID allowlist."""
    import re

    src = open("labgrid/resource/udev.py", encoding="utf-8").read()
    block = re.search(r"class USBDebugger.*?return super\(\).filter_match", src, re.S).group(0)
    pairs = re.findall(r'\("([0-9a-f]{4})", "([0-9a-f]{4})"\)', block)
    assert ("1366", "0101") in pairs, "SEGGER J-Link PLUS missing"
    assert ("1fc9", "0143") in pairs, "NXP MCU-Link missing"


def test_mcu_flash_reports_unavailable_probe_distinctly():
    """An unavailable probe must not be reported as a missing driver.

    Regression test: a wrong udev match in the exporter config left the
    USBDebugger resource with avail=False, and mcu-flash then claimed the
    target had no driver, which sent users looking in the wrong place.
    """
    import inspect

    from labgrid.remote.client import ClientSession

    src = inspect.getsource(ClientSession.mcu_flash)
    # the probe availability is checked before the driver lookup
    assert src.index("not any(r.avail") < src.index("has no usable LinkServerDriver")
    # and the message points at the real cause
    assert "ID_SERIAL_SHORT is the probe's serial number" in src
    assert "no USBDebugger resource" in src


# --- options mixed with the ADDR FILE pairs ---
def _parse_mcu_flash(monkeypatch, tail):
    """Run labgrid-client's parser for 'mcu-flash' and return the namespace."""
    import contextlib
    import io

    from labgrid.remote import client as client_mod

    captured = {}

    def fake_start_session(*args, **kwargs):
        captured["args"] = kwargs.get("extra", {}).get("args")
        raise SystemExit(99)

    monkeypatch.setattr("sys.argv", ["labgrid-client", "-p", "place", "mcu-flash"] + tail)
    monkeypatch.setattr(client_mod, "start_session", fake_start_session)
    monkeypatch.setattr(client_mod.StepLogger, "start", classmethod(lambda cls, *a, **kw: None))

    err = io.StringIO()
    code = None
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        with pytest.raises(SystemExit) as excinfo:
            client_mod.main()
        code = excinfo.value.code

    return captured.get("args"), code, err.getvalue()


def test_client_mcu_flash_subcommand_exists():
    """labgrid-client must expose mcu-flash, so fc-client inherits it."""
    from labgrid.remote.client import ClientSession

    assert callable(ClientSession.mcu_flash)


@pytest.mark.parametrize(
    "argv, action, images",
    [
        (["mcu-flash", "flash"], "flash", []),
        (["mcu-flash", "erase"], "erase", []),
        (["mcu-flash", "reset"], "reset", []),
        (
            ["mcu-flash", "load", "0x10014000", "zephyr.signed.bin"],
            "load",
            ["0x10014000", "zephyr.signed.bin"],
        ),
        # the documented two-image MCUboot flow, given inline
        (
            [
                "mcu-flash", "flash",
                "0x10000000", "mcuboot.bin",
                "0x10014000", "zephyr.signed.bin",
            ],
            "flash",
            ["0x10000000", "mcuboot.bin", "0x10014000", "zephyr.signed.bin"],
        ),
        # a single quoted argument, as is easy to produce via fc-client
        (
            ["mcu-flash", "flash", "0x10000000 mcuboot.bin"],
            "flash",
            ["0x10000000 mcuboot.bin"],
        ),
    ],
)
def test_client_mcu_flash_argument_parsing(monkeypatch, argv, action, images):
    """The CLI must accept the documented action/addr/filename combinations."""
    from labgrid.remote import client as client_mod

    ns, code, stderr = _parse_mcu_flash(monkeypatch, argv[1:])

    assert "unrecognized arguments" not in stderr
    assert code == 99
    assert ns.command == "mcu-flash"
    assert ns.action == action
    assert ns.images == images
    assert ns.func is client_mod.ClientSession.mcu_flash


def test_mcu_flash_accepts_inline_images():
    """Images must be usable without an environment config.

    Regression test: 'mcu-flash flash' used to only read images from an env
    YAML, so running it through fc-client (which passes no -c) always failed
    with "no images configured for flashing".
    """
    import inspect

    from labgrid.remote.client import ClientSession

    src = inspect.getsource(ClientSession.mcu_flash)
    # command line pairs are parsed and preferred
    assert "self.args.images" in src
    assert "drv.flash(images)" in src
    # a quoted "ADDR FILE" argument is split too
    assert "arg.split()" in src
    # odd numbers of values are rejected
    assert "% 2 != 0" in src
    # and the empty case explains both ways to supply images
    assert "no images to flash" in src


def test_mcu_flash_accepts_device_and_tool_overrides():
    """device/probe/tool must be settable without an environment config.

    Regression test: 'device' is a driver argument, so running mcu-flash without
    -c/LG_ENV created the driver with device=None and flashing failed even
    though the board config defined it.
    """
    import inspect

    from labgrid.remote.client import ClientSession

    src = inspect.getsource(ClientSession.mcu_flash)
    assert "drv.device = self.args.device" in src
    assert "drv.probe_serial = self.args.probe_serial" in src
    assert "drv.tool = self.args.tool" in src


@pytest.mark.parametrize("option, attr, value", [
    ("--device", "device", "MCXN947"),
    ("--probe-serial", "probe_serial", "JXBUBRGU"),
    ("--tool", "tool", "/usr/local/LinkServer_24.9.75/LinkServer"),
])
def test_client_mcu_flash_parses_overrides(monkeypatch, option, attr, value):
    ns, code, stderr = _parse_mcu_flash(monkeypatch, ["flash", option, value])

    assert "unrecognized arguments" not in stderr
    assert code == 99
    assert getattr(ns, attr) == value


def test_client_mcu_flash_rejects_unknown_action(monkeypatch):
    from labgrid.remote import client as client_mod

    monkeypatch.setattr("sys.argv", ["labgrid-client", "-p", "place", "mcu-flash", "bogus"])
    monkeypatch.setattr(client_mod.StepLogger, "start", classmethod(lambda cls, *a, **kw: None))
    with pytest.raises(SystemExit) as excinfo:
        client_mod.main()
    # argparse exits with status 2 on an invalid choice
    assert excinfo.value.code == 2


# --- the driver picks up its own settings from the board config ---


def _write_board_config(boards, place):
    boards.mkdir(parents=True, exist_ok=True)
    (boards / f"{place}_remote.yaml").write_text(
        "targets:\n"
        "  main:\n"
        "    resources:\n"
        f"      RemotePlace:\n        name: '{place}'\n"
        "    drivers:\n"
        "      LinkServerDriver:\n"
        "        device: 'MCXN947'\n"
        "        images:\n"
        "          - addr: '0x10000000'\n"
        "            image: 'mcuboot'\n"
        "          - addr: '0x10014000'\n"
        "            image: 'signed_app'\n"
        "images:\n"
        "  mcuboot: 'bin/mcuboot.bin'\n"
        "  signed_app: 'bin/zephyr.signed.bin'\n"
        "tools:\n"
        "  linkserver: '/opt/LinkServer/LinkServer'\n"
    )


def test_driver_reads_config_when_created_without_env(tmp_path, monkeypatch):
    """The driver finds the board config itself.

    Regression test: created without an environment (as 'labgrid-client
    mcu-flash' does without -c/LG_ENV), the driver had device=None even though
    the board config defined it.
    """
    from labgrid import Target

    place = "mr-mcxn-t1-oflo-bu01"
    _write_board_config(tmp_path / "labgrid-config" / "boards", place)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LG_CONFIG_DIR", raising=False)

    t = Target(place)                      # no env, like the client does
    USBDebugger(t, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(t, name=None)     # no arguments at all

    assert d.device == "MCXN947"
    assert [i.addr for i in d.images] == ["0x10000000", "0x10014000"]
    assert d.tool == "/opt/LinkServer/LinkServer"
    # the discovered config also resolves image keys
    assert d._config.get_image_path("mcuboot").endswith("bin/mcuboot.bin")


def test_driver_config_honours_lg_config_dir(tmp_path, monkeypatch):
    from labgrid import Target

    place = "vmu-tropic-bu01"
    _write_board_config(tmp_path / "elsewhere" / "boards", place)
    monkeypatch.setenv("LG_CONFIG_DIR", str(tmp_path / "elsewhere"))
    monkeypatch.chdir(tmp_path)

    t = Target(place)
    USBDebugger(t, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(t, name=None)
    assert d.device == "MCXN947"


def test_explicit_arguments_win_over_config(tmp_path, monkeypatch):
    """A value passed to the driver must not be replaced by the config."""
    from labgrid import Target

    place = "mr-mcxn-t1-oflo-bu01"
    _write_board_config(tmp_path / "labgrid-config" / "boards", place)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LG_CONFIG_DIR", raising=False)

    t = Target(place)
    USBDebugger(t, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(t, name=None, device="MIMXRT1064xxxxA:EVK-MIMXRT1064")
    assert d.device == "MIMXRT1064xxxxA:EVK-MIMXRT1064"


def test_driver_without_config_keeps_defaults(tmp_path, monkeypatch):
    """No config anywhere must not break driver creation."""
    from labgrid import Target

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("LG_CONFIG_DIR", raising=False)

    t = Target("no-such-place")
    USBDebugger(t, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(t, name=None)
    assert d.device is None
    assert d.images == []
    assert d.tool == "LinkServer"          # the built-in default


def test_board_config_candidates_cover_expected_roots(monkeypatch):
    from labgrid.config import board_config_candidates

    monkeypatch.delenv("LG_CONFIG_DIR", raising=False)
    paths = board_config_candidates("some-place")
    assert any(p.startswith("labgrid-config/boards") for p in paths)
    assert any(".fc_env/labgrid-tests/labgrid-config" in p for p in paths)
    assert all(p.endswith("some-place_remote.yaml") for p in paths)

    monkeypatch.setenv("LG_CONFIG_DIR", "/tmp/cfg")
    paths = board_config_candidates("some-place")
    # the explicit directory is searched first
    assert paths[0] == "/tmp/cfg/boards/some-place_remote.yaml"


@pytest.mark.parametrize("tail", [
    ["flash", "--device", "MCXN947", "0x10000000", "/tftpboot/mcuboot.bin"],
    ["flash", "--device=MCXN947", "0x10000000", "/tftpboot/mcuboot.bin"],
    ["flash", "0x10000000", "/tftpboot/mcuboot.bin", "--device", "MCXN947"],
])
def test_options_may_precede_the_image_pairs(monkeypatch, tail):
    """An option before the ADDR FILE pairs must not discard them.

    Regression test: 'images' is a nargs='*' positional, and argparse stops
    filling it once an option follows, so
    'mcu-flash flash --device MCXN947 0x10000000 mcuboot.bin' failed with
    "unrecognized arguments: 0x10000000 mcuboot.bin".
    """

    args, code, stderr = _parse_mcu_flash(monkeypatch, tail)

    assert "unrecognized arguments" not in stderr
    assert code == 99, "parsing should succeed and reach the session"
    assert args.device == "MCXN947"
    assert args.images == ["0x10000000", "/tftpboot/mcuboot.bin"]


def test_unknown_option_is_still_rejected(monkeypatch):
    """Collecting leftovers must not silently swallow a typo."""

    _, code, stderr = _parse_mcu_flash(
        monkeypatch, ["flash", "--nope", "0x10000000", "/x.bin"]
    )

    assert code == 2
    assert "unrecognized arguments: --nope" in stderr


def test_linkserver_probe_precedes_device_in_every_subcommand(target):
    """LinkServer's usage is 'flash [OPTIONS] DEVICE COMMAND'.

    Regression test: --probe was emitted after the device name, so LinkServer
    parsed it as the COMMAND, printed its usage and flashed nothing while still
    exiting successfully.
    """
    r = NetworkUSBDebugger(
        target, name=None, host="exporter", busnum=1, devnum=2, path="1-2",
        vendor_id=0x1fc9, model_id=0x0090, usb_serial="JXBUBRGU",
    )
    r.avail = True
    d = LinkServerDriver(target, name=None, device="MCXN947")

    for args in (
        d._load_args("0x10000000", "mcuboot.bin"),
        d._reset_args(),
        d._common_args() + ["erase"],
    ):
        assert args[0] == "flash"
        probe_at = args.index("--probe")
        device_at = args.index("MCXN947")
        assert probe_at < device_at, f"--probe must precede DEVICE in {args}"
        # the subcommand follows the device name
        assert args[device_at + 1] in ("load", "reset", "erase")


def test_usage_output_is_treated_as_a_failure(target):
    """A tool that only prints its usage must not look like a successful flash.

    Regression test: LinkServer rejects a malformed command line by printing its
    usage and still exits 0, so a run that wrote nothing was reported as done.
    """
    from labgrid.driver.exception import ExecutionError

    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")

    usage = (
        b"Usage: LinkServer flash [OPTIONS] DEVICE COMMAND [ARGS]...\n"
        b"  Flash operations\n"
    )
    with pytest.raises(ExecutionError) as excinfo:
        d._check_output(["flash", "MCXN947", "--probe", "X", "load"], usage)
    assert "printed its usage" in str(excinfo.value)


def test_normal_output_is_accepted(target):
    """A real flash run must not be mistaken for a usage dump."""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")

    # an excerpt of a successful run on the bench
    ok = (
        b"Nt: Loading 'mcuboot.bin' Binary 0x10000000 len 0xD7C0\n"
        b"Pb: (100) Finished writing Flash successfully.\n"
    )
    d._check_output(["flash", "--probe", "X", "MCXN947", "load"], ok)  # must not raise
    d._check_output(["flash"], None)                                  # nor on no output


# --- images that only exist on the exporter ---


def _remote_probe(target, host="exporter"):
    r = NetworkUSBDebugger(
        target, name=None, host=host, busnum=1, devnum=2, path="1-2",
        vendor_id=0x1fc9, model_id=0x0090, usb_serial="JXBUBRGU",
    )
    r.avail = True
    return r


def test_local_image_is_still_copied(target, tmp_path, monkeypatch):
    """A file present on the client keeps being synced, as before."""
    _remote_probe(target)
    d = LinkServerDriver(target, name=None, device="MCXN947")

    image = tmp_path / "mcuboot.bin"
    image.write_bytes(b"\x00")

    synced = {}

    class FakeManagedFile:
        def __init__(self, filename, resource):
            synced["filename"] = filename

        def sync_to_resource(self):
            synced["synced"] = True

        def get_remote_path(self):
            return "/var/cache/labgrid/user/hash/mcuboot.bin"

    monkeypatch.setattr("labgrid.driver.mcuflashdriver.ManagedFile", FakeManagedFile)

    assert d._resolve(str(image)) == "/var/cache/labgrid/user/hash/mcuboot.bin"
    assert synced["synced"] is True
    assert synced["filename"] == str(image)


def test_image_only_on_exporter_is_used_directly(target, monkeypatch):
    """A path missing locally but present on the exporter must be accepted.

    Regression test: running the client from another host failed outright
    because only the client's filesystem was consulted, even though the images
    were already on the exporter (e.g. in /tftpboot).
    """
    _remote_probe(target)
    d = LinkServerDriver(target, name=None, device="MCXN947")

    remote_only = "/tftpboot/mr-mcxn-t1-oflo-bu01_mcuboot.bin"
    assert not os.path.exists(remote_only), "test needs a path absent locally"

    monkeypatch.setattr(
        LinkServerDriver, "_exists_on_exporter", lambda self, f: f == remote_only
    )
    # no copy must be attempted for a file we do not have
    monkeypatch.setattr(
        "labgrid.driver.mcuflashdriver.ManagedFile",
        lambda *a, **kw: pytest.fail("must not sync a file that is not local"),
    )

    assert d._resolve(remote_only) == remote_only


def test_image_missing_on_both_sides_is_reported(target, monkeypatch):
    """If neither side has the file, say so and name both."""
    from labgrid.driver.exception import ExecutionError

    _remote_probe(target, host="lw15019.ro-buh01.nxp.com")
    d = LinkServerDriver(target, name=None, device="MCXN947")

    monkeypatch.setattr(LinkServerDriver, "_exists_on_exporter", lambda self, f: False)

    with pytest.raises(ExecutionError) as excinfo:
        d._resolve("/tftpboot/nope.bin")

    msg = str(excinfo.value)
    assert "/tftpboot/nope.bin" in msg
    assert "lw15019.ro-buh01.nxp.com" in msg          # names the exporter checked


def test_exporter_check_uses_ssh_and_quotes_the_path(target, monkeypatch):
    """The remote check must run over the resource's host, safely quoted."""
    _remote_probe(target, host="exporter-1")
    d = LinkServerDriver(target, name=None, device="MCXN947")

    calls = {}

    class FakeConn:
        def run(self, cmd):
            calls["cmd"] = cmd
            return ([], [], 0)

    def fake_open(host):
        calls["host"] = host
        return FakeConn()

    monkeypatch.setattr(
        "labgrid.driver.mcuflashdriver.sshmanager",
        type("M", (), {"open": staticmethod(fake_open)})(),
    )

    assert d._exists_on_exporter("/tftpboot/a b.bin") is True
    assert calls["host"] == "exporter-1"
    # the space must be quoted, or test would see two arguments
    assert "'/tftpboot/a b.bin'" in calls["cmd"]
    assert calls["cmd"].startswith("test -r ")


def test_exporter_check_survives_ssh_failure(target, monkeypatch):
    """An unreachable exporter must not raise from the existence check."""
    _remote_probe(target)
    d = LinkServerDriver(target, name=None, device="MCXN947")

    def boom(host):
        raise OSError("ssh: connect failed")

    monkeypatch.setattr(
        "labgrid.driver.mcuflashdriver.sshmanager",
        type("M", (), {"open": staticmethod(boom)})(),
    )

    assert d._exists_on_exporter("/tftpboot/a.bin") is False


def test_local_exporter_does_not_get_a_remote_check(target):
    """With a local USBDebugger there is no remote side to consult."""
    USBDebugger(target, name=None, match={"sys_name": "1-12"})
    d = LinkServerDriver(target, name=None, device="MCXN947")

    assert d._exists_on_exporter("/tftpboot/a.bin") is False


def test_client_keeps_non_local_paths_verbatim(monkeypatch):
    """The client must not rewrite a path that only exists on the exporter.

    Regression test: every image was passed through os.path.abspath(), which
    resolved it against the client's working directory and made it impossible
    for the driver to find it on the exporter.
    """
    ns, code, stderr = _parse_mcu_flash(
        monkeypatch, ["flash", "0x10000000", "/tftpboot/only-on-exporter.bin"]
    )

    assert code == 99
    assert ns.images == ["0x10000000", "/tftpboot/only-on-exporter.bin"]


# --- choosing between two flash drivers on one place ---


def test_client_mcu_flash_parses_driver_choice(monkeypatch):
    """--driver reaches the namespace so a specific driver can be forced."""
    ns, code, stderr = _parse_mcu_flash(
        monkeypatch, ["flash", "--driver", "PyOCDFlashDriver"]
    )
    assert "unrecognized arguments" not in stderr
    assert code == 99
    assert ns.driver == "PyOCDFlashDriver"


def test_client_mcu_flash_rejects_unknown_driver(monkeypatch):
    """argparse must reject a driver outside the known flash drivers."""
    _, code, stderr = _parse_mcu_flash(
        monkeypatch, ["flash", "--driver", "NotADriver"]
    )
    assert code == 2
    assert "invalid choice" in stderr


def test_mcu_flash_driver_selection_restricts_candidates():
    """--driver must narrow the auto-detect list to the chosen class.

    Regression test: with both a LinkServerDriver and a PyOCDFlashDriver on one
    place the auto-pick always took LinkServer first, so the pyocd one could
    never be reached from the CLI.
    """
    import inspect

    from labgrid.remote.client import ClientSession

    src = inspect.getsource(ClientSession.mcu_flash)
    assert "candidates = (self.args.driver,)" in src
    assert 'candidates = ("LinkServerDriver", "PyOCDFlashDriver")' in src
