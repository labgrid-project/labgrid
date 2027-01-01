import pytest
import serial.rfc2217 as rfc2217

from labgrid.driver import SerialDriver
from labgrid.driver.serialdriver import _RFC2217Serial
from labgrid.exceptions import NoSupplierFoundError


class TestSerialDriver:
    def test_instanziation_fail_missing_port(self, target):
        with pytest.raises(NoSupplierFoundError):
            SerialDriver(target, "serial")

    def test_instanziation(self, target, serial_port, mocker):
        serial_mock = mocker.patch("serial.Serial")
        s = SerialDriver(target, "serial")
        assert isinstance(s, SerialDriver)
        assert target.drivers[0] == s

    def test_write(self, target, serial_port, mocker):
        serial_mock = mocker.patch("serial.Serial")
        s = SerialDriver(target, "serial")
        target.activate(s)
        s.write(b"testdata")
        serial_mock.return_value.open.assert_called_once_with()
        serial_mock.return_value.write.assert_called_once_with(b"testdata")

    @pytest.mark.parametrize(
        "param",
        [
            [1, 1, None, 1],  # old test case
            [3, 2, None, 3],
            [3, 2, 5, 3],
            [3, 2, 1, 1],
            [1, 2, 1, 1],
        ],
    )
    # param = [size, in_waiting, max_size, out]
    def test_read(self, target, serial_port, mocker, param):
        serial_mock = mocker.patch("serial.Serial")
        serial_mock.return_value.in_waiting = param[1]
        s = SerialDriver(target, "serial")
        target.activate(s)
        s.read(size=param[0], max_size=param[2])
        serial_mock.return_value.open.assert_called_once_with()
        # assert 'read' called once with correct return:
        serial_mock.return_value.read.assert_called_once_with(param[3])

    def test_close(self, target, serial_port, mocker):
        serial_mock = mocker.patch("serial.Serial")
        s = SerialDriver(target, "serial")
        target.activate(s)
        s.close()
        serial_mock.return_value.open.assert_called_once_with()
        serial_mock.return_value.close.assert_called_once_with()

    def test_deactivate(self, target, serial_port, mocker):
        serial_mock = mocker.patch("serial.Serial")
        s = SerialDriver(target, "serial")
        target.activate(s)
        target.deactivate(s)
        serial_mock.return_value.open.assert_called_once_with()
        serial_mock.return_value.close.assert_called_once_with()

    def test_rfc2711_instanziation(self, target, serial_rfc2711_port, mocker):
        serial_mock = mocker.patch("labgrid.driver.serialdriver._RFC2217Serial")
        s = SerialDriver(target, "serial")
        assert isinstance(s, SerialDriver)
        assert target.drivers[0] == s
        serial_mock.assert_called_once_with()

    def test_raw_instanziation(self, target, serial_raw_port, mocker):
        serial_mock = mocker.patch("serial.serial_for_url")
        s = SerialDriver(target, "serial")
        assert isinstance(s, SerialDriver)
        assert target.drivers[0] == s
        serial_mock.assert_called_once_with("socket://", do_not_open=True)


def _rfc2217_connection(mocker):
    """An unopened _RFC2217Serial with the option state open() sets up,
    and nothing sent on the network."""
    s = _RFC2217Serial()
    mocker.patch.object(s, "rfc2217_send_subnegotiation")
    sub = rfc2217.TelnetSubnegotiation
    s._rfc2217_port_settings = {
        "baudrate": sub(s, "baudrate", rfc2217.SET_BAUDRATE, rfc2217.SERVER_SET_BAUDRATE),
        "datasize": sub(s, "datasize", rfc2217.SET_DATASIZE, rfc2217.SERVER_SET_DATASIZE),
        "parity": sub(s, "parity", rfc2217.SET_PARITY, rfc2217.SERVER_SET_PARITY),
        "stopsize": sub(s, "stopsize", rfc2217.SET_STOPSIZE, rfc2217.SERVER_SET_STOPSIZE),
    }
    s._rfc2217_options = {
        "purge": sub(s, "purge", rfc2217.PURGE_DATA, rfc2217.SERVER_PURGE_DATA),
        "control": sub(s, "control", rfc2217.SET_CONTROL, rfc2217.SERVER_SET_CONTROL),
    }
    s._rfc2217_options.update(s._rfc2217_port_settings)
    return s


def _answer(s, option, value):
    s._telnet_process_subnegotiation(rfc2217.COM_PORT_OPTION + option + value)


def test_rfc2217_unrequested_answers_ignored(mocker):
    """ser2net repeats its settings, SERVER_SET_CONTROL included, before
    the client's first SET_CONTROL: that must neither raise in the reader
    thread nor stop later requests from completing."""
    s = _rfc2217_connection(mocker)
    baud = b"\x00\x01\xc2\x00"
    settings = [
        ("baudrate", rfc2217.SERVER_SET_BAUDRATE, baud),
        ("datasize", rfc2217.SERVER_SET_DATASIZE, b"\x08"),
        ("parity", rfc2217.SERVER_SET_PARITY, b"\x01"),
        ("stopsize", rfc2217.SERVER_SET_STOPSIZE, b"\x01"),
    ]
    for name, _, value in settings:
        s._rfc2217_port_settings[name].set(value)
    for _, option, value in settings:
        _answer(s, option, value)

    # the burst: a repeated baudrate answer, and a control answer before
    # any control request (pySerial 3.5: TypeError on len(None))
    _answer(s, rfc2217.SERVER_SET_BAUDRATE, baud)
    _answer(s, rfc2217.SERVER_SET_CONTROL, rfc2217.SET_CONTROL_USE_NO_FLOW_CONTROL)

    control = s._rfc2217_options["control"]
    assert control.state == rfc2217.INACTIVE
    control.set(rfc2217.SET_CONTROL_DTR_ON)
    _answer(s, rfc2217.SERVER_SET_CONTROL, rfc2217.SET_CONTROL_DTR_ON)
    assert control.active

    purge = s._rfc2217_options["purge"]
    purge.set(rfc2217.PURGE_RECEIVE_BUFFER)
    _answer(s, rfc2217.SERVER_PURGE_DATA, rfc2217.PURGE_RECEIVE_BUFFER)
    assert purge.active
    assert all(o.active for o in s._rfc2217_port_settings.values())


def test_rfc2217_answer_after_activation_ignored(mocker):
    """A repeated answer with another value doesn't turn an acknowledged
    option into a rejected one."""
    s = _rfc2217_connection(mocker)
    control = s._rfc2217_options["control"]
    control.set(rfc2217.SET_CONTROL_RTS_ON)
    _answer(s, rfc2217.SERVER_SET_CONTROL, rfc2217.SET_CONTROL_RTS_ON)
    _answer(s, rfc2217.SERVER_SET_CONTROL, rfc2217.SET_CONTROL_USE_NO_FLOW_CONTROL)
    assert control.active


def test_rfc2217_notifications_still_processed(mocker):
    """Server notifications aren't answers: they still reach pySerial."""
    s = _rfc2217_connection(mocker)
    _answer(s, rfc2217.SERVER_NOTIFY_MODEMSTATE, b"\x11")
    assert s._modemstate == 0x11
