from unittest.mock import Mock

import pytest

import telnetlib3

from labgrid import Target
from labgrid.driver import ExecutionError, NetworkPowerDriver
from labgrid.protocol import PowerProtocol, ResetProtocol
from labgrid.resource import NetworkPowerPort


@pytest.fixture
def power(monkeypatch):
    connection = Mock()
    connection.__enter__ = Mock(return_value=connection)
    connection.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(telnetlib3, 'Telnet', Mock(return_value=connection))
    target = Target('test')
    NetworkPowerPort(target, 'port', model='wti', host='telnet://:s%40cret@pdu.example.com', index='3')
    driver = NetworkPowerDriver(target, 'power')
    target.activate(driver)
    yield driver, connection
    target.cleanup()


@pytest.mark.parametrize('prompt', [b'NPS> ', b'IPS> ', b'NBB> '])
@pytest.mark.parametrize('state', [True, False])
def test_set_and_get(power, prompt, state):
    driver, connection = power
    assert isinstance(driver, (PowerProtocol, ResetProtocol))
    table = b'1 | other ON | OFF |\r\n3 | target | ' + (b'ON' if state else b'OFF') + b' |\r\n'
    connection.expect.side_effect = [(0, None, prompt), (0, None, prompt), (0, None, table + prompt), EOFError]
    (driver.on if state else driver.off)()
    assert [c.args[0] for c in connection.write.call_args_list] == [
        b's@cret\r\n', b'/On 3\r\n' if state else b'/Off 3\r\n', b'/S\r\n', b'/X\r\n']
    connection.expect.side_effect = [(0, None, prompt), (0, None, table + prompt), EOFError]
    assert driver.get() == state
    telnetlib3.Telnet.assert_called_with('pdu.example.com', 23, timeout=10.0)


@pytest.mark.parametrize('table', [b'13 | wrong outlet | ON |\r\n', b'3 | target | UNKNOWN |\r\n',
                                   b'3 | one | ON |\r\n3 | two | OFF |\r\n'])
def test_bad_status(power, table):
    driver, connection = power
    connection.expect.side_effect = [(0, None, b'NPS> '), (0, None, table + b'NPS> '), EOFError]
    with pytest.raises(ExecutionError, match='status'):
        driver.get()


def test_rejected_command(power):
    driver, connection = power
    connection.expect.side_effect = [(0, None, b'NPS> '), (0, None, b'Invalid command\r\nNPS> '),
                                     (0, None, b'3 | target | OFF |\r\nNPS> '), EOFError]
    with pytest.raises(ExecutionError, match='requested state'):
        driver.on()


def test_prompt_timeout(power):
    driver, connection = power
    connection.expect.return_value = (-1, None, b'Password:')
    with pytest.raises(ExecutionError, match='prompt'):
        driver.get()


def test_disconnect(power):
    driver, connection = power
    connection.expect.side_effect = EOFError
    with pytest.raises(ExecutionError, match='connection failed'):
        driver.get()
    connection.__exit__.assert_called_once()


@pytest.mark.parametrize('index', [0, 9])
def test_invalid_index(power, index):
    driver, _ = power
    driver.port.index = str(index)
    with pytest.raises(ValueError, match='index'):
        driver.get()
    telnetlib3.Telnet.assert_not_called()


def test_cycle(power, monkeypatch):
    driver, _ = power
    actions = []
    monkeypatch.setattr(driver.backend, 'power_set',
                        lambda host, port, index, value: actions.append(value))
    monkeypatch.setattr('labgrid.driver.powerdriver.time.sleep', actions.append)
    driver.cycle()
    assert actions == [False, 2.0, True]


@pytest.mark.parametrize('port', [None, 2323])
def test_proxy(power, monkeypatch, port):
    driver, connection = power
    driver.target.deactivate(driver)
    if port is not None:
        driver.port.host += f':{port}'
    monkeypatch.setattr('labgrid.util.proxy.ProxyManager._force_proxy', 'proxy.example.com')
    forward = Mock(return_value=12345)
    monkeypatch.setattr('labgrid.util.proxy.sshmanager.request_forward', forward)
    driver.target.activate(driver)

    connection.expect.side_effect = [(0, None, b'NPS> '),
                                     (0, None, b'3 | target | ON |\r\nNPS> '), EOFError]
    assert driver.get()
    forward.assert_called_once_with('proxy.example.com', 'pdu.example.com', port or 23)
    telnetlib3.Telnet.assert_called_once_with('localhost', 12345, timeout=10.0)
    connection.write.assert_any_call(b's@cret\r\n')


def test_passwordless_ipv6(power):
    driver, connection = power
    driver.target.deactivate(driver)
    driver.port.host = 'telnet://[2001:db8::1]'
    driver.target.activate(driver)

    connection.expect.side_effect = [(0, None, b'IPS> '),
                                     (0, None, b'3 | target | OFF\r\nIPS> '), EOFError]
    assert driver.get() is False
    telnetlib3.Telnet.assert_called_once_with('2001:db8::1', 23, timeout=10.0)
    assert [call.args[0] for call in connection.write.call_args_list] == [b'/S\r\n', b'/X\r\n']
