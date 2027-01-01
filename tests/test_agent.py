import os
import socket
import subprocess
import shutil
import sys

import pytest
from py.path import local

import labgrid.util.agentwrapper
from labgrid.util.agentwrapper import AgentError, AgentException, AgentWrapper
from labgrid.util.agent import b2s, s2b, py2s, s2py

@pytest.fixture(scope='function')
def subprocess_mock(mocker):
    import subprocess

    original = subprocess.Popen

    agent = local(labgrid.util.agentwrapper.__file__).dirpath('agent.py')

    def run(args, **kwargs):
        assert args[0] in ['rsync', 'ssh', 'which']
        if args[0] == 'rsync':
            src = local(args[-2])
            assert src == agent
            dst = args[-1]
            assert ':' in dst
            dst = dst.split(':', 1)[1]
            assert '/' not in dst
            assert dst.startswith('.labgrid_agent')
            return original(['true'], **kwargs)
        elif args[0] == 'ssh':
            assert '--' in args
            args = args[args.index('--')+1:]
            assert len(args) == 2
            assert args[0] in ['labgrid-python3', 'python3', 'which']
            if args[0] in ['python3', 'labgrid-python3']:
                assert args[1].startswith('.labgrid_agent')
                # we need to use the original here to get the coverage right
                return original([sys.executable, str(agent)], **kwargs)
            else:
                lg_py3_env = 'true' if shutil.which('labgrid-python3') else 'false'
                return original([lg_py3_env], **kwargs)

    mocker.patch('subprocess.Popen', run)
    mocker.patch.object(labgrid.util.agentwrapper.sshmanager, 'get', FakeSSHConnection)


class FakeSSHConnection:
    def __init__(self, host):
        self.host = host

    def get_prefix(self):
        return ['ssh', self.host]

    def put_file(self, local_file, remote_path, *, quiet=False):
        pass

    def run(self, command):
        return [], [], 0 if shutil.which('labgrid-python3') else 1

def test_create(subprocess_mock):
    aw = AgentWrapper('localhost')
    aw.close()

def test_call(subprocess_mock):
    aw = AgentWrapper('localhost')
    assert aw.call('test') == []
    assert aw.call('test', 0) == [0]
    assert aw.call('test', 0, 1) == [1, 0]
    assert aw.call('test', 'foo') == ['foo']
    assert aw.call('test', '{') == ['{']

def test_proxy(subprocess_mock):
    aw = AgentWrapper('localhost')
    assert aw.test() == []
    assert aw.test( 0, 1) == [1, 0]

def test_bytes(subprocess_mock):
    aw = AgentWrapper('localhost')
    assert s2b(aw.test(b2s(b'\x00foo'))[0]) == b'\x00foo'

def test_pydata(subprocess_mock):
    with AgentWrapper('localhost') as aw:
        d = s2py(aw.test(py2s((1, 'foo', True)))[0])
        assert isinstance(d, tuple)
        assert d == (1, 'foo', True)

def test_exception(subprocess_mock):
    aw = AgentWrapper('localhost')

    with pytest.raises(AgentException) as excinfo:
        aw.error('foo')
    assert excinfo.value.args == ("ValueError('foo')",)

    with pytest.raises(AgentException) as excinfo:
        aw.error('bar')
    assert excinfo.value.args == ("ValueError('bar')",)

def test_error(subprocess_mock):
    aw = AgentWrapper('localhost')
    aw.agent.stdin.write(b'\x00')
    with pytest.raises(AgentError):
        aw.test()

def test_close_after_agent_exited(subprocess_mock):
    aw = AgentWrapper('localhost')
    agent = aw.agent
    agent.kill()
    agent.wait()
    aw.close()
    assert aw.agent is None
    assert agent.stdin.closed

def test_call_after_agent_exited(subprocess_mock):
    aw = AgentWrapper('localhost')
    aw.agent.kill()
    aw.agent.wait()
    with pytest.raises(AgentError, match='exited unexpectedly'):
        aw.test()
    assert aw.agent is None

def test_agent_exits_during_call(tmp_path):
    (tmp_path / 'exiting.py').write_text(
        'import os\n'
        'methods = {"exit": lambda: os._exit(3)}\n'
    )
    aw = AgentWrapper(None)
    exiting = aw.load('exiting', path=str(tmp_path))
    with pytest.raises(AgentError, match=r'exited unexpectedly \(exit code 3\)'):
        exiting.exit()
    assert aw.agent is None

def test_call_after_close(subprocess_mock):
    aw = AgentWrapper('localhost')
    aw.close()
    with pytest.raises(AgentError, match='is closed'):
        aw.test()

def test_module(subprocess_mock):
    aw = AgentWrapper('localhost')
    dummy = aw.load('dummy')
    assert dummy.neg(1) == -1

def test_local():
    aw = AgentWrapper(None)

    assert aw.test() == []
    assert aw.test( 0, 1) == [1, 0]

    assert s2b(aw.test(b2s(b'\x00foo'))[0]) == b'\x00foo'

    with pytest.raises(AgentException) as excinfo:
        aw.error('foo')
    assert excinfo.value.args == ("ValueError('foo')",)

    with pytest.raises(AgentException) as excinfo:
        aw.error('bar')
    assert excinfo.value.args == ("ValueError('bar')",)

    dummy = aw.load('dummy')
    assert dummy.neg(1) == -1


def test_local_fdpass():
    aw = AgentWrapper(None)

    result = aw.test_fd()
    assert isinstance(result, tuple)
    assert result[0] == "dummy"
    assert isinstance(result[1], int)

    with os.fdopen(result[1]) as f:
        fdpath = os.readlink(f"/proc/self/fd/{f.fileno()}")
        assert fdpath.startswith("/memfd:test_fd")


def test_local_close_fdpass():
    aw = AgentWrapper(None)
    fdpass = aw.fdpass
    aw.close()
    assert aw.fdpass is None
    assert fdpass.fileno() == -1


@pytest.mark.parametrize('module_name', [
    'deditec_relais8',
    'sysfsgpio',
    'usb_hid_relay'
])
def test_all_modules(module_name: str) -> None:
    aw = AgentWrapper(None)

    aw.load(module_name)
    methods = aw.list()
    assert f'{module_name}.set' in methods
    assert f'{module_name}.get' in methods

def test_import_modules():
    import labgrid.util.agents
    import labgrid.util.agents.dummy
    from labgrid.util.agents import deditec_relais8, sysfsgpio
