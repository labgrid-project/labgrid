import argparse
import pytest
from shutil import which
import socket
import subprocess

from labgrid.resource.remote import NetworkUSBDebugger
from labgrid.resource.udev import USBDebugger
from labgrid.driver.openocddriver import OpenOCDDebugDriver, OpenOCDDriver
from labgrid.remote.client import ClientSession
from labgrid.util.helper import get_free_port


pytestmark = pytest.mark.skipif(not which("openocd"), reason="openocd not available")


def test_openocd_resource(target):
    r = USBDebugger(target, name=None, match={"sys_name": "1-12"})


def test_openocd_driver_activate(target):
    r = USBDebugger(target, name=None, match={"sys_name": "1-12"})
    r.avail = True
    d = OpenOCDDriver(target, name=None)
    target.activate(d)


def test_openocd_driver(target, tmpdir):
    r = USBDebugger(target, name=None, match={"sys_name": "1-12"})
    r.avail = True
    d = OpenOCDDriver(target, name=None, load_commands=["shutdown"])
    target.activate(d)
    d.load(__file__)

    with pytest.raises(subprocess.CalledProcessError):
        d.execute(["invalid_command_labgrid"])

    d.execute(["shutdown"])


@pytest.fixture
def debug_driver(target, tmp_path):
    config = tmp_path / "dummy.cfg"
    config.write_text("adapter driver dummy\n")
    r = USBDebugger(target, name=None, match={"sys_name": "1-12"})
    r.avail = True
    d = OpenOCDDebugDriver(target, name=None, config=str(config))
    target.activate(d)
    yield d
    target.deactivate(d)


@pytest.fixture
def agent(mocker):
    wrapper = mocker.patch("labgrid.driver.openocddriver.AgentWrapper").return_value
    wrapper.agent.poll.return_value = None
    agent = wrapper.load.return_value
    agent.start.return_value = {"ports": {"gdb": [4000]}, "output": []}
    agent.stop.return_value = []
    agent.get_status.return_value = True
    return agent


def connect(port):
    socket.create_connection(("127.0.0.1", port), timeout=5).close()


def test_openocd_debug_server(debug_driver):
    port = get_free_port()
    ports = debug_driver.start({"telnet": port, "tcl": None})

    assert list(ports) == ["telnet", "tcl"]
    assert ports["telnet"] == [port]
    connect(port)
    connect(ports["tcl"][0])
    assert debug_driver.get_status()

    debug_driver.stop()

    assert not debug_driver.get_status()
    with pytest.raises(OSError):
        connect(port)


def test_openocd_debug_server_remote(target, agent, mocker):
    r = NetworkUSBDebugger(target, name=None, host="exporter", busnum=1, devnum=2, path="1-2", vendor_id=1, model_id=2)
    mocker.patch.object(r.manager, "poll")
    r.avail = True
    ssh = mocker.patch("labgrid.util.proxy.sshmanager.get").return_value
    ssh.add_port_forward.side_effect = lambda host, port, local_port: local_port
    d = OpenOCDDebugDriver(target, name=None)
    target.activate(d)
    port = get_free_port()

    assert d.start({"gdb": port}) == {"gdb": [port]}
    assert "gdb_port 0" in agent.start.call_args.args[0]
    ssh.add_port_forward.assert_called_once_with("localhost", 4000, port)

    d.stop()

    ssh.remove_port_forward.assert_called_once_with("localhost", 4000)


def test_openocd_client_debug(target, debug_driver, agent, mocker, capsys):
    session = object.__new__(ClientSession)
    session.args = argparse.Namespace(name=None, gdb=None, telnet=None, tcl=None)
    session.get_acquired_place = lambda: argparse.Namespace(name="test")
    session._get_target = lambda place: target
    mocker.patch("labgrid.remote.client.time", **{"sleep.side_effect": KeyboardInterrupt})

    session.debug()

    assert "gdb server listening on localhost:4000\n" in capsys.readouterr().out
    agent.stop.assert_called_once()
