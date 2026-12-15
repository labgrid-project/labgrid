import types
from unittest.mock import MagicMock

import pytest

pytest.importorskip("pyftdi")

from labgrid.driver import ftdimpssedriver
from labgrid.driver.ftdimpssedriver import FTDIMPSSEDriver
from labgrid.remote.client import ClientSession, InteractiveCommandError, get_parser
from labgrid.remote.exporter import USBFTDIMPSSEExport
from labgrid.resource.common import ResourceManager
from labgrid.resource.remote import NetworkFTDIMPSSE
from labgrid.resource.udev import FTDIMPSSE
from labgrid.util.agents import ftdimpsse
from pyftdi.i2c import I2cNackError

NETWORK_KWARGS = {
    "host": "exporter",
    "busnum": 1,
    "devnum": 39,
    "path": "1-12.4.2",
    "vendor_id": 0x0403,
    "model_id": 0x6010,
}


class FakeWrapper:
    instances = []

    def __init__(self, host):
        self.host = host
        self.closed = False
        self.proxy = MagicMock()
        FakeWrapper.instances.append(self)

    def load(self, name):
        self.agent_name = name
        return self.proxy

    def close(self):
        self.closed = True


@pytest.fixture(autouse=True)
def clear_fake_wrappers():
    FakeWrapper.instances.clear()
    yield
    FakeWrapper.instances.clear()


@pytest.fixture
def fake_wrapper(monkeypatch):
    monkeypatch.setattr(ftdimpssedriver, "AgentWrapper", FakeWrapper)
    return FakeWrapper


def test_ftdimpsse_resource_create(target, monkeypatch):
    monkeypatch.setattr(FTDIMPSSE, "manager_cls", ResourceManager)
    resource = FTDIMPSSE(target, name=None)

    assert resource.match["DEVTYPE"] == "usb_device"
    assert resource.serial is None


def test_ftdimpsse_resource_filters_supported_devices(target, monkeypatch):
    monkeypatch.setattr(FTDIMPSSE, "manager_cls", ResourceManager)
    resource = FTDIMPSSE(target, name=None)

    def device(vendor_id, model_id):
        return types.SimpleNamespace(
            device_type="usb_device",
            properties={
                "ID_VENDOR_ID": vendor_id,
                "ID_MODEL_ID": model_id,
            },
        )

    assert resource.filter_match(device("0403", "6010")) is True
    assert resource.filter_match(device("0403", "6011")) is True
    assert resource.filter_match(device("0403", "6001")) is False
    assert resource.filter_match(device("1a86", "6010")) is False


def test_network_ftdimpsse_resource_create(target, monkeypatch):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, **NETWORK_KWARGS)

    assert resource.host == "exporter"
    assert resource.serial is None


def test_network_ftdimpsse_resource_serial(target, monkeypatch):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, serial="ABC123", **NETWORK_KWARGS)

    assert resource.serial == "ABC123"

    with pytest.raises(TypeError):
        NetworkFTDIMPSSE(target, name=None, serial=123, **NETWORK_KWARGS)


def test_ftdimpsse_driver_create(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    NetworkFTDIMPSSE(target, name=None, serial="ABC123", **NETWORK_KWARGS)

    driver = FTDIMPSSEDriver(target, name=None)

    assert driver.ftdichip == "2232h"
    assert driver.mask is None
    assert driver.val is None


def test_ftdimpsse_driver_rejects_unknown_chip(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    NetworkFTDIMPSSE(target, name=None, **NETWORK_KWARGS)

    with pytest.raises(ValueError):
        FTDIMPSSEDriver(target, name=None, ftdichip="232h")


def test_ftdimpsse_driver_activates_wrapper_for_network_port(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, **NETWORK_KWARGS)
    resource.avail = True

    driver = FTDIMPSSEDriver(target, name=None)
    target.activate(driver)
    driver.i2cdetect()

    assert len(FakeWrapper.instances) == 1
    wrapper = FakeWrapper.instances[0]
    assert wrapper.host == "exporter"
    assert wrapper.agent_name == "ftdimpsse"

    target.deactivate(driver)
    assert wrapper.closed is True


def test_ftdimpsse_driver_activates_local_wrapper_for_udev_port(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(FTDIMPSSE, "manager_cls", ResourceManager)
    resource = FTDIMPSSE(target, name=None)
    resource.avail = True

    driver = FTDIMPSSEDriver(target, name=None)
    target.activate(driver)
    driver.i2cdetect()

    assert len(FakeWrapper.instances) == 1
    assert FakeWrapper.instances[0].host is None


def test_ftdimpsse_driver_urls(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, serial="ABC123", **NETWORK_KWARGS)
    resource.avail = True

    driver = FTDIMPSSEDriver(target, name=None)
    target.activate(driver)

    assert driver.dump_eeprom() == driver.proxy.dump_eeprom.return_value
    driver.proxy.dump_eeprom.assert_called_once_with("ftdi://ftdi:2232h:ABC123/1")

    driver.i2cdetect()
    driver.proxy.i2cdetect.assert_called_with("ftdi://ftdi:2232h:ABC123/2", 0x6000, 0x2000)

    driver.ftdichip = "4232h"
    driver.i2cdetect()
    driver.proxy.i2cdetect.assert_called_with("ftdi://ftdi:4232h:ABC123/2", 0x20, 0x20)


def test_ftdimpsse_driver_url_without_serial(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, **NETWORK_KWARGS)
    resource.avail = True

    driver = FTDIMPSSEDriver(target, name=None)
    target.activate(driver)

    driver.i2cdetect()
    driver.proxy.i2cdetect.assert_called_with("ftdi://ftdi:2232h/2", 0x6000, 0x2000)


def test_ftdimpsse_driver_mask_val_override(target, monkeypatch, fake_wrapper):
    monkeypatch.setattr(NetworkFTDIMPSSE, "manager_cls", ResourceManager)
    resource = NetworkFTDIMPSSE(target, name=None, **NETWORK_KWARGS)
    resource.avail = True

    driver = FTDIMPSSEDriver(target, name=None, mask=0x03, val=0x02)
    target.activate(driver)

    driver.i2ctransfer(["0x50", "r2"])
    driver.proxy.i2ctransfer.assert_called_once_with("ftdi://ftdi:2232h/2", 0x03, 0x02, ["0x50", "r2"])


def test_ftdimpsse_export_params():
    export = object.__new__(USBFTDIMPSSEExport)
    export.host = "exporter"
    export.local = types.SimpleNamespace(
        busnum=1,
        devnum=39,
        path="1-12.4.2",
        vendor_id=0x0403,
        model_id=0x6010,
        serial="ABC123",
    )

    assert export._get_params() == {
        "host": "exporter",
        "busnum": 1,
        "devnum": 39,
        "path": "1-12.4.2",
        "vendor_id": 0x0403,
        "model_id": 0x6010,
        "serial": "ABC123",
    }


def make_client_session(target, mocker, driver, args):
    session = object.__new__(ClientSession)
    session.args = args
    session.get_acquired_place = lambda: types.SimpleNamespace(name="test")
    session._get_target = lambda place: target
    session._get_driver_or_new = mocker.MagicMock(return_value=driver)
    return session


def test_ftdimpsse_client_dump_eeprom(target, mocker, capsys):
    driver = types.SimpleNamespace(dump_eeprom=mocker.MagicMock(return_value=("serial: ABC123", "0000 -  00 01 02")))
    session = make_client_session(target, mocker, driver, types.SimpleNamespace(subcommand="dump-eeprom"))

    session.ftdi_mpsse_cmd()

    session._get_driver_or_new.assert_called_once_with(target, "FTDIMPSSEDriver")
    out = capsys.readouterr().out
    assert "serial: ABC123" in out
    assert "0000 -  00 01 02" in out


def test_ftdimpsse_client_i2cdetect(target, mocker, capsys):
    driver = types.SimpleNamespace(i2cdetect=mocker.MagicMock(return_value="   0  1  2\n00: -- --"))
    session = make_client_session(target, mocker, driver, types.SimpleNamespace(subcommand="i2cdetect"))

    session.ftdi_mpsse_cmd()

    assert "00: -- --" in capsys.readouterr().out


def test_ftdimpsse_client_i2ctransfer(target, mocker, capsys):
    driver = types.SimpleNamespace(i2ctransfer=mocker.MagicMock(return_value="0xAA 0xBB"))
    args = types.SimpleNamespace(subcommand="i2ctransfer", i2c_args=["0x50", "w1", "0x0c", "r2"])
    session = make_client_session(target, mocker, driver, args)

    session.ftdi_mpsse_cmd()

    driver.i2ctransfer.assert_called_once_with(["0x50", "w1", "0x0c", "r2"])
    assert "0xAA 0xBB" in capsys.readouterr().out


def test_ftdimpsse_client_unknown_subcommand(target, mocker):
    driver = types.SimpleNamespace()
    session = make_client_session(target, mocker, driver, types.SimpleNamespace(subcommand="bogus"))

    with pytest.raises(InteractiveCommandError) as excinfo:
        session.ftdi_mpsse_cmd()

    assert excinfo.value.exitcode == 2


def test_ftdimpsse_client_parser_subcommands():
    parser = get_parser()

    args = parser.parse_args(["ftdi", "dump-eeprom"])
    assert args.func is ClientSession.ftdi_mpsse_cmd
    assert args.subcommand == "dump-eeprom"

    args = parser.parse_args(["ftdi", "i2cdetect"])
    assert args.subcommand == "i2cdetect"

    args = parser.parse_args(["ftdi", "i2ctransfer", "0x50", "w1", "0x0c", "r2"])
    assert args.subcommand == "i2ctransfer"
    assert args.i2c_args == ["0x50", "w1", "0x0c", "r2"]

    with pytest.raises(SystemExit):
        parser.parse_args(["ftdi"])


class TestFtdimpsseAgent:
    def test_dump_eeprom(self, monkeypatch):
        instances = []

        class FakeEeprom:
            def __init__(self):
                self.opened = None
                self.closed = False
                self.data = b"\x00\x01\x02"
                instances.append(self)

            def open(self, url):
                self.opened = url

            def dump_config(self, file=None):
                print("serial: ABC123", file=file)

            def close(self):
                self.closed = True

        monkeypatch.setattr(ftdimpsse, "FtdiEeprom", FakeEeprom)
        agent = ftdimpsse.FtdiMpsseAgent()

        config, hex_dump = agent.dump_eeprom("ftdi://ftdi:2232h:ABC123/1")

        assert config == "serial: ABC123\n"
        assert hex_dump == ftdimpsse.hexdump(b"\x00\x01\x02")
        assert instances[0].opened == "ftdi://ftdi:2232h:ABC123/1"
        assert instances[0].closed is True

    def test_i2cdetect(self, monkeypatch):
        ack_addrs = {0x03, 0x50}
        gpio_calls = []

        class FakePort:
            def __init__(self, addr):
                self.addr = addr

            def write(self, data):
                pass

            def read(self, count):
                if self.addr not in ack_addrs:
                    raise I2cNackError("nack")
                return []

        class FakeGpio:
            def set_direction(self, mask, direction):
                gpio_calls.append(("set_direction", mask, direction))

            def write(self, val):
                gpio_calls.append(("write", val))

        class FakeController:
            def __init__(self):
                self.url = None
                self.terminated = False

            def configure(self, url, frequency=0):
                self.url = (url, frequency)

            def get_gpio(self):
                return FakeGpio()

            def get_port(self, addr):
                return FakePort(addr)

            def terminate(self):
                self.terminated = True

        monkeypatch.setattr(ftdimpsse, "I2cController", FakeController)
        agent = ftdimpsse.FtdiMpsseAgent()

        out = agent.i2cdetect("ftdi://ftdi:2232h:ABC123/2", 0x6000, 0x2000)

        assert gpio_calls == [("set_direction", 0x6000, 0x6000), ("write", 0x2000)]
        lines = out.splitlines()
        assert lines[0] == "     0  1  2  3  4  5  6  7  8  9  a  b  c  d  e  f"
        assert len(lines) == 9
        # ACK at 0x03 (row 0) and 0x50 (row 5)
        assert lines[1].startswith("00:") and " 03" in lines[1] and " --" in lines[1]
        assert lines[6].startswith("50:") and lines[6].split()[1] == "50"

    def test_i2cdetect_configure_failure_raises(self, monkeypatch):
        class FakeController:
            def configure(self, url, frequency=0):
                raise IOError("device not found")

            def terminate(self):
                pass

        monkeypatch.setattr(ftdimpsse, "I2cController", FakeController)
        agent = ftdimpsse.FtdiMpsseAgent()

        with pytest.raises(RuntimeError, match="Bus scan failed"):
            agent.i2cdetect("ftdi://ftdi:2232h:ABC123/2", 0x6000, 0x2000)

    def test_i2cdetect_wake_nack_and_read_error(self, monkeypatch):
        class FakePort:
            def write(self, data):
                raise I2cNackError("no device at 0x00")

            def read(self, count):
                raise OSError("bus fault")

        class FakeGpio:
            def set_direction(self, mask, direction):
                pass

            def write(self, val):
                pass

        class FakeController:
            def configure(self, url, frequency=0):
                pass

            def get_gpio(self):
                return FakeGpio()

            def get_port(self, addr):
                return FakePort()

            def terminate(self):
                pass

        monkeypatch.setattr(ftdimpsse, "I2cController", FakeController)
        agent = ftdimpsse.FtdiMpsseAgent()

        out = agent.i2cdetect("ftdi://ftdi:2232h:ABC123/2", 0x6000, 0x2000)

        # wake token NACK is ignored, per-address errors show as "??"
        assert " ??" in out
        assert " --" not in out

    def test_i2ctransfer_parse_errors(self):
        agent = ftdimpsse.FtdiMpsseAgent()

        assert agent.i2ctransfer("url", 0, 0, []).startswith("Usage:")
        assert "Invalid I2C target address" in agent.i2ctransfer("url", 0, 0, ["xyz", "r1"])
        assert "Syntax error parsing action token" in agent.i2ctransfer("url", 0, 0, ["0x50", "x1"])
        assert "ran out of arguments" in agent.i2ctransfer("url", 0, 0, ["0x50", "w2", "0x00"])

    def test_i2ctransfer_read_write(self, monkeypatch):
        port_calls = []

        class FakePort:
            def write(self, data):
                port_calls.append(("write", list(data)))

            def read(self, count):
                port_calls.append(("read", count))
                return [0xAA, 0xBB][:count]

        class FakeGpio:
            def set_direction(self, mask, direction):
                port_calls.append(("set_direction", mask))

            def write(self, val):
                port_calls.append(("gpio_write", val))

        class FakeController:
            def configure(self, url, frequency=0):
                port_calls.append(("configure", url, frequency))

            def get_gpio(self):
                return FakeGpio()

            def get_port(self, addr):
                port_calls.append(("get_port", addr))
                return FakePort()

            def terminate(self):
                port_calls.append(("terminate",))

        monkeypatch.setattr(ftdimpsse, "I2cController", FakeController)
        agent = ftdimpsse.FtdiMpsseAgent()

        out = agent.i2ctransfer("ftdi://ftdi:2232h:ABC123/2", 0x6000, 0x2000, ["0x50", "w1", "0x0c", "r2"])

        assert out == "0xAA 0xBB"
        assert ("configure", "ftdi://ftdi:2232h:ABC123/2", 100000.0) in port_calls
        assert ("get_port", 0x50) in port_calls
        assert ("write", [0x0C]) in port_calls
        assert ("read", 2) in port_calls
        assert ("terminate",) in port_calls

    def test_i2ctransfer_data_parse_error(self):
        agent = ftdimpsse.FtdiMpsseAgent()

        assert "Error parsing data byte sequence" in agent.i2ctransfer("url", 0, 0, ["0x50", "w1", "zz"])

    def _make_faulty_controller(self, monkeypatch, port_exc=None, get_port_exc=None):
        class FakeGpio:
            def set_direction(self, mask, direction):
                pass

            def write(self, val):
                pass

        class FakePort:
            def write(self, data):
                raise port_exc

            def read(self, count):
                return []

        class FakeController:
            def configure(self, url, frequency=0):
                pass

            def get_gpio(self):
                return FakeGpio()

            def get_port(self, addr):
                if get_port_exc:
                    raise get_port_exc
                return FakePort()

            def terminate(self):
                pass

        monkeypatch.setattr(ftdimpsse, "I2cController", FakeController)

    def test_i2ctransfer_nack(self, monkeypatch):
        self._make_faulty_controller(monkeypatch, port_exc=I2cNackError("nack"))
        agent = ftdimpsse.FtdiMpsseAgent()

        out = agent.i2ctransfer("url", 0, 0, ["0x50", "w1", "0x0c"])

        assert "0x50" in out and "NACK'd" in out

    def test_i2ctransfer_execution_fault(self, monkeypatch):
        self._make_faulty_controller(monkeypatch, get_port_exc=IOError("device busy"))
        agent = ftdimpsse.FtdiMpsseAgent()

        out = agent.i2ctransfer("url", 0, 0, ["0x50", "r1"])

        assert out.startswith("Execution Fault")

    def test_get_agent_singleton(self, monkeypatch):
        monkeypatch.setattr(ftdimpsse, "_agent", None)

        agent = ftdimpsse._get_agent()

        assert isinstance(agent, ftdimpsse.FtdiMpsseAgent)
        assert ftdimpsse._get_agent() is agent

    def test_handle_wrappers(self, monkeypatch):
        class FakeAgent:
            def __init__(self):
                self.calls = []

            def dump_eeprom(self, url):
                self.calls.append(("dump_eeprom", url))
                return "config"

            def i2cdetect(self, url, mask, val):
                self.calls.append(("i2cdetect", url, mask, val))
                return "grid"

            def i2ctransfer(self, url, mask, val, args):
                self.calls.append(("i2ctransfer", url, mask, val, tuple(args)))
                return "data"

        fake_agent = FakeAgent()
        monkeypatch.setattr(ftdimpsse, "_agent", fake_agent)

        assert ftdimpsse.methods["dump_eeprom"]("u1") == "config"
        assert ftdimpsse.methods["i2cdetect"]("u2", 1, 2) == "grid"
        assert ftdimpsse.methods["i2ctransfer"]("u3", 1, 2, ["r1"]) == "data"
        assert fake_agent.calls == [
            ("dump_eeprom", "u1"),
            ("i2cdetect", "u2", 1, 2),
            ("i2ctransfer", "u3", 1, 2, ("r1",)),
        ]

    def test_agent_methods_registry(self):
        assert set(ftdimpsse.methods.keys()) == {"dump_eeprom", "i2cdetect", "i2ctransfer"}
