from unittest.mock import Mock, call, patch

import pytest
import yaml

from labgrid import Environment, Target
from labgrid.driver.adb import ADBDriver
from labgrid.driver.dfudriver import DFUDriver
from labgrid.driver.fastbootdriver import AndroidFastbootDriver
from labgrid.driver.openocddriver import OpenOCDDriver
from labgrid.driver.powerdriver import USBPowerDriver
from labgrid.driver.quartushpsdriver import QuartusHPSDriver
from labgrid.driver.usbloader import BDIMXUSBDriver, IMXUSBDriver, MXSUSBDriver, RKUSBDriver, UUUDriver
from labgrid.driver.usbsdmuxdriver import USBSDMuxDriver
from labgrid.driver.usbsdwire3driver import USBSDWire3Driver
from labgrid.resource.adb import USBADBDevice
from labgrid.resource.remote import (
    NetworkAlteraUSBBlaster,
    NetworkDFUDevice,
    NetworkIMXUSBLoader,
    NetworkMXSUSBLoader,
    NetworkRKUSBLoader,
    NetworkUSBPowerPort,
    NetworkUSBSDMuxDevice,
    NetworkUSBSDWire3Device,
    RemoteAndroidUSBFastboot,
    RemoteUSBResource,
)
from labgrid.util.helper import processwrapper


SSH = ["ssh", "exporter", "--"]
WRAPPER = ["env", "LC_ALL=C"]


@pytest.fixture
def usb_driver(tmp_path, monkeypatch):
    monkeypatch.setattr(RemoteUSBResource, "manager_cls", Mock())
    monkeypatch.setattr(RemoteUSBResource, "command_prefix", SSH)

    def make(driver_cls, resource_cls, *tools, **resource_args):
        env = None
        if tools:
            config = tmp_path / "tools.yaml"
            config.write_text(
                yaml.safe_dump(
                    {
                        "tools": {tool: " ".join([*WRAPPER, tool]) for tool in tools},
                        "images": {"loader": "/tmp/loader.bin"},
                    }
                )
            )
            env = Environment(str(config))
        target = Target("test", env=env)
        resource = resource_cls(target, None, "exporter", 1, 2, "1-2.3", None, None, **resource_args)
        resource.avail = True
        driver = driver_cls(target, None)
        target.activate(driver)
        return driver

    return make


def test_adb_command_prefix():
    driver = ADBDriver.__new__(ADBDriver)
    driver.tool = ["env", "ADB_TRACE=1", "adb"]
    driver.device = USBADBDevice(None, None, "serial")
    driver.on_activate()

    assert driver._base_command == ["env", "ADB_TRACE=1", "adb", "-s", "serial"]


def test_openocd_command_prefix():
    driver = OpenOCDDriver.__new__(OpenOCDDriver)
    driver.tool = ["podman", "exec", "tools", "openocd"]
    driver.search = []
    driver.config = []
    driver.interface_config = None
    driver.board_config = None
    driver.interface = Mock(path="1-2.3")
    driver.interface.wrap_command.side_effect = lambda command: command

    with patch("labgrid.driver.openocddriver.processwrapper.check_output") as run:
        driver._run_commands(["shutdown"])

    assert run.call_args.args[0][:4] == ["podman", "exec", "tools", "openocd"]


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize(
    "driver_cls, resource_cls, tool, args",
    [
        (MXSUSBDriver, NetworkMXSUSBLoader, "mxs-usb-loader", ["0"]),
        (IMXUSBDriver, NetworkIMXUSBLoader, "imx-usb-loader", ["-p", "1-2.3", "-c"]),
        (BDIMXUSBDriver, NetworkIMXUSBLoader, "imx_usb", ["--bus=1", "--device=2"]),
        (UUUDriver, NetworkIMXUSBLoader, "uuu-loader", []),
    ],
)
def test_usb_loader_command(usb_driver, configured, driver_cls, resource_cls, tool, args):
    driver = usb_driver(driver_cls, resource_cls, *([tool] if configured else []))
    with patch("labgrid.driver.usbloader.ManagedFile") as managed, patch.object(processwrapper, "check_output") as run:
        managed.return_value.get_remote_path.return_value = "/tmp/firmware image.bin"
        driver.load("firmware.bin")

    prefix = [*WRAPPER, tool] if configured else [tool]
    run.assert_called_once_with([*SSH, *prefix, *args, "'/tmp/firmware image.bin'"], print_on_silent_log=True)


def test_rockchip_loader_commands(usb_driver):
    driver = usb_driver(RKUSBDriver, NetworkRKUSBLoader, "rk-usb-loader")
    driver.usb_loader = "loader"
    with patch("labgrid.driver.usbloader.ManagedFile") as managed, patch.object(processwrapper, "check_output") as run:
        managed.return_value.get_remote_path.side_effect = ["/cache/loader.bin", "/cache/firmware.bin"]
        driver.load("firmware.bin")

    prefix = [*SSH, *WRAPPER, "rk-usb-loader"]
    assert run.call_args_list == [
        call([*prefix, "db", "/cache/loader.bin"], print_on_silent_log=True),
        call([*prefix, "wl", "0x40", "/cache/firmware.bin"], print_on_silent_log=True),
    ]


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_quartus_commands(usb_driver, wrapper):
    tools = ["quartus_hps", "jtagconfig"] if wrapper else []
    driver = usb_driver(QuartusHPSDriver, NetworkAlteraUSBBlaster, *tools)
    with (
        patch("labgrid.driver.quartushpsdriver.ManagedFile") as managed,
        patch("labgrid.driver.quartushpsdriver.subprocess.Popen") as jtag,
        patch.object(processwrapper, "check_output") as run,
    ):
        managed.return_value.get_remote_path.return_value = "/cache/firmware.bin"
        jtag.return_value.communicate.return_value = b"2) USB-Blaster [1-2.3]\n  4BA00477   SOCVHPS\n", b""
        driver.flash("firmware.bin", address=0x1000)
        driver.erase(address=0x1000, size=0x2000)

    assert [entry.args[0] for entry in jtag.call_args_list] == [[*SSH, *wrapper, "jtagconfig"]] * 2
    prefix = [*SSH, *wrapper, "quartus_hps", "--cable=2"]
    assert run.call_args_list == [
        call([*prefix, "--addr=0x1000", "--operation=P", "/cache/firmware.bin"]),
        call([*prefix, "--operation=E", "--addr=0x1000", "--size=0x2000"]),
    ]


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_usbsdmux_commands(usb_driver, wrapper):
    tools = ["usbsdmux"] if wrapper else []
    driver = usb_driver(USBSDMuxDriver, NetworkUSBSDMuxDevice, *tools, control_path="/dev/sg1")
    with (
        patch.object(processwrapper, "check_output") as run,
        patch("labgrid.driver.usbsdmuxdriver.subprocess.run") as query,
    ):
        query.return_value.stdout = b"host\n"
        driver.set_mode("HOST")
        assert driver.get_mode() == "host"

    prefix = [*SSH, *wrapper, "usbsdmux", "/dev/sg1"]
    run.assert_called_once_with([*prefix, "host"])
    assert query.call_args.args[0] == [*prefix, "get"]


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_sdwire_commands(usb_driver, wrapper):
    tools = ["sdwire"] if wrapper else []
    with (
        patch.object(processwrapper, "check_output", return_value=b"1234 dut\n") as run,
        patch("labgrid.driver.usbsdwire3driver.subprocess.run") as query,
    ):
        query.return_value.stdout = b"1234 SDWire\n"
        driver = usb_driver(USBSDWire3Driver, NetworkUSBSDWire3Device, *tools, control_serial="1234")
        driver.set_mode("dut")
        assert driver.get_mode() == "dut"

    prefix = [*SSH, *wrapper, "sdwire"]
    assert query.call_args.args[0] == [*prefix, "list"]
    assert run.call_args_list == [
        call([*prefix, "switch", "-s", "1234", "dut"]),
        call([*prefix, "state", "-s", "1234"]),
    ]


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_usb_power_commands(usb_driver, wrapper):
    tools = ["uhubctl"] if wrapper else []
    driver = usb_driver(USBPowerDriver, NetworkUSBPowerPort, *tools, index=2)
    with patch.object(processwrapper, "check_output", return_value=b"  Port 2: power\n") as run:
        driver.on()
        assert driver.get() is True

    prefix = [*SSH, *wrapper, "uhubctl", "-l", "1-2.3", "-p", "2"]
    assert run.call_args_list == [call([*prefix, "-r", "100", "-a", "on"]), call(prefix)]


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_fastboot_command(usb_driver, wrapper):
    tools = ["fastboot"] if wrapper else []
    driver = usb_driver(AndroidFastbootDriver, RemoteAndroidUSBFastboot, *tools)
    with patch.object(processwrapper, "check_output") as run:
        driver("getvar", "version")

    run.assert_called_once_with(
        [*SSH, *wrapper, "fastboot", "-s", "usb:1-2.3", "getvar", "version"], print_on_silent_log=True
    )


@pytest.mark.parametrize("wrapper", [[], WRAPPER])
def test_dfu_configured_command(usb_driver, wrapper):
    tools = ["dfu-util"] if wrapper else []
    driver = usb_driver(DFUDriver, NetworkDFUDevice, *tools)
    with patch.object(processwrapper, "check_output") as run:
        driver.list()

    run.assert_called_once_with([*SSH, *wrapper, "dfu-util", "-p", "1-2.3", "--list"], print_on_silent_log=True)
