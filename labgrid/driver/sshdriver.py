"""The SSHDriver uses SSH as a transport to implement CommandProtocol, FileTransferProtocol and PortForwardProtocol"""

import contextlib
import getpass
import os
import re
import stat
import shlex
import shutil
import subprocess
import tempfile
import time
import warnings
from functools import cached_property

import attr
import pexpect

from ..factory import target_factory
from ..protocol import CommandProtocol, FileTransferProtocol, PortForwardProtocol
from .commandmixin import CommandMixin
from .common import Driver
from ..step import step
from .exception import ExecutionError
from ..util.helper import get_free_port
from ..util.proxy import proxymanager
from ..util.timeout import Timeout
from ..util.ssh import get_ssh_connect_timeout


class SSHDriverProcess:
    def __init__(self, sub):
        self._sub = sub

    @property
    def exitcode(self):
        """
        The exit code of the process, or ``None`` if the process has not exited
        """
        if self._sub.isalive():
            return None

        if self._sub.exitstatus is None:
            return -self._sub.signalstatus
        return self._sub.exitstatus

    def read_nonblocking(self, size=1, timeout=-1):
        """
        Reads from the remote process. For a detailed description, see
        :py:meth:`pexpect.spawn.read_nonblocking`.

        Note:
            This does an unbuffered read from the process, meaning that it may
            behave strangely if mixed with calls to :py:meth:`expect`.

        Note:
            The ``timeout`` is for the first character read. The call returns
            as soon as any characters are available, which may be fewer than
            ``size``.
        """
        return self._sub.read_nonblocking(size, timeout)

    def read(self, size=1, timeout=-1):
        """
        Reads at most ``size`` bytes from the remote process. If ``EOF``
        occurs, returns the bytes read up to that point (which may be 0).
        ``timeout`` specifies the maximum amount of time to wait for the data.
        A ``timeout`` of ``None`` means to wait forever (if ``EOF`` does not
        occur first). A ``timeout`` of ``-1`` means to wait for the default
        timeout.

        If no data or ``EOF`` occurs before the timeout, a ``pexpect.TIMEOUT``
        exception is raised. Data received so far is not lost, a later
        :meth:`read` or :py:meth:`expect` returns it.

        Note:
            Unlike :py:meth:`read_nonblocking`, this uses the buffered process
            output and thus works with :py:meth:`expect`.

        Note:
            Unlike :py:meth:`read_nonblocking`, the ``timeout`` is for the
            entire call, not a single character.
        """
        pattern = re.compile(b".{%d}" % size, re.DOTALL)
        if self._sub.expect([pattern, pexpect.EOF], timeout=timeout) == 0:
            return self._sub.after
        return self._sub.before

    @step(args=["data"])
    def write(self, data):
        """
        Writes data to the remote process. For a detailed description, see
        :py:meth:`pexpect.spawn.write`
        """
        self._sub.write(data)

    @step(result=True)
    def poll(self):
        """
        Checks if the process is alive and returns the exitcode if it has
        exited. If the process has not exited, returns ``None``
        """
        return self.exitcode

    @step()
    def stop(self):
        """
        Stops the running command, which will receive a SIGHUP

        Note that not all processes will terminate on SIGHUP, specially if they
        fork or daemonize.
        """
        self._sub.close(True)

    @step(args=["pattern", "timeout"], result=True)
    def expect(self, pattern, *, timeout=-1):
        """
        Searches through the output for a pattern, or timeout. For a detailed
        description, see :py:meth:`pexpect.spawn.expect`.

        Note:
            This API buffers the output to look for patterns and may behave
            unexpectedly if combined with :py:meth:`read_nonblocking`.
        """
        index = self._sub.expect(pattern, timeout=timeout)
        return index, self._sub.before, self._sub.match, self._sub.after

    @step(result=True)
    def wait(self):
        """
        Waits for the process to terminate and returns the exit code. For
        detailed information, see :py:meth:`pexpect.spawn.wait`.

        This does not consume any output from the process, so if the process
        produces any output it may block indefinitely, waiting for the output
        to be consumed before it can terminate. To prevent this, use one of the
        read() APIs to wait for EOF before calling this.

        Note that if the process never exits, this will wait forever.
        """
        self._sub.wait()
        return self.exitcode

    @step(args=["char"])
    def sendcontrol(self, char):
        """
        Sends a control character to the process. For detailed information, see
        :py:meth:`pexpect.spawn.sendcontrol`.
        """
        self._sub.sendcontrol(char)

    def __enter__(self):
        return self

    def __exit__(self, typ, value, traceback):
        self.stop()
        return False


@target_factory.reg_driver
@attr.s(eq=False)
class SSHDriver(CommandMixin, Driver, CommandProtocol, FileTransferProtocol, PortForwardProtocol):
    """SSHDriver - Driver to execute commands via SSH"""
    bindings = {"networkservice": "NetworkService", }
    priorities = {CommandProtocol: 10, FileTransferProtocol: 10, PortForwardProtocol: 10}
    keyfile = attr.ib(default="", validator=attr.validators.instance_of(str))
    extra_options = attr.ib(default="", validator=attr.validators.instance_of((str, list)))
    stderr_merge = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    connection_timeout = attr.ib(default=float(get_ssh_connect_timeout()), validator=attr.validators.instance_of(float))
    explicit_sftp_mode = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    explicit_scp_mode = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    username = attr.ib(default="", validator=attr.validators.instance_of(str))
    password = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self._keepalive = None
        self._ssh = self._get_tool("ssh")
        self._scp = self._get_tool("scp")
        self._sshfs = self._get_tool("sshfs")
        self._fusermount = self._get_tool("fusermount")
        self._rsync = self._get_tool("rsync")
        self._processes = []

    def _get_tool(self, name):
        if self.target.env:
            return self.target.env.config.get_tool(name)
        return name

    def _get_username(self):
        """Get the username from this class or from NetworkService"""
        return self.username or self.networkservice.username

    def _get_password(self):
        """Get the password from this class or from NetworkService"""
        if self.password is not None:
            return self.password
        return self.networkservice.password

    def on_activate(self):
        self.ssh_prefix = ["-o", "LogLevel=ERROR"]
        if self.keyfile:
            keyfile_path = self.keyfile
            if self.target.env:
                keyfile_path = self.target.env.config.resolve_path(self.keyfile)
            self.ssh_prefix += ["-i", keyfile_path ]
        if self._get_password() is None:
            self.ssh_prefix += ["-o", "PasswordAuthentication=no"]

        if self.extra_options:
            if isinstance(self.extra_options, str):
                self.ssh_prefix += shlex.split(self.extra_options)
            elif isinstance(self.extra_options, list):
                self.ssh_prefix.extend(self.extra_options)

        self.control = self._start_own_master()
        self.ssh_prefix += ["-F", "none"]
        if self.control:
            self.ssh_prefix += ["-o", f"ControlPath={self.control.replace('%', '%%')}"]

        self._keepalive = None
        self._start_keepalive()

    def on_deactivate(self):
        assert not self._processes, "Deactivating while a command process is running is not allowed"
        try:
            self._stop_keepalive()
        finally:
            self._cleanup_own_master()

    @property
    def skip_deactivate_on_export(self):
        # We need to keep the connection to the target open.
        return True

    def _start_own_master(self):
        """Starts a controlmaster connection in a temporary directory."""

        timeout = Timeout(self.connection_timeout)

        # Retry start of controlmaster, to allow handle failures such as
        # connection refused during target startup
        connect_timeout = round(timeout.remaining)
        while True:
            try:
                return self._start_own_master_once(connect_timeout)
            except ExecutionError as e:
                if timeout.expired:
                    raise Exception("Timeout while waiting for ssh connection") from e
                time.sleep(0.5)
                connect_timeout = round(timeout.remaining)

    def _start_own_master_once(self, timeout):

        self.tmpdir = tempfile.mkdtemp(prefix='lg-ssh-')
        control = os.path.join(
            self.tmpdir, f'control-{self.networkservice.address}'
        )

        args = [self._ssh, "-f", *self.ssh_prefix, "-x", "-o", f"ConnectTimeout={timeout}",
                 "-o", "ControlPersist=300", "-o",
                 "UserKnownHostsFile=/dev/null", "-o", "StrictHostKeyChecking=no",
                 "-o", "ServerAliveInterval=15", "-MN", "-S", control.replace('%', '%%'), "-p",
                 str(self.networkservice.port)]
        if username := self._get_username():
            args += ["-l", username]
        args += [self.networkservice.address]

        # proxy via the exporter if we have an ifname suffix
        address = self.networkservice.address
        if address.count('%') > 1:
            raise ValueError(f"Multiple '%' found in '{address}'.")
        if '%' in address:
            address, ifname = address.split('%', 1)
        else:
            ifname = None

        proxy_cmd = proxymanager.get_command(self.networkservice, address, self.networkservice.port, ifname)
        if proxy_cmd:  # only proxy if needed
            args += [
                "-o", f"ProxyCommand={' '.join(proxy_cmd)} 2>{self.tmpdir}/proxy-stderr"
            ]

        env = os.environ.copy()
        pass_file = ''
        password = self._get_password()
        if password is not None:
            fd, pass_file = tempfile.mkstemp()
            os.fchmod(fd, stat.S_IRWXU)
            #with openssh>=8.4 SSH_ASKPASS_REQUIRE can be used to force SSH_ASK_PASS
            #openssh<8.4 requires the DISPLAY var and a detached process with start_new_session=True
            env = {'SSH_ASKPASS': pass_file, 'DISPLAY':'', 'SSH_ASKPASS_REQUIRE':'force'}
            with open(fd, 'w') as f:
                f.write("#!/bin/sh\necho " + shlex.quote(password))

        self.process = subprocess.Popen(args, env=env,
                                        stdout=subprocess.PIPE,
                                        stderr=subprocess.STDOUT,
                                        stdin=subprocess.DEVNULL,
                                        start_new_session=True)

        try:
            subprocess_timeout = timeout + 5
            return_value = self.process.wait(timeout=subprocess_timeout)
            if return_value != 0:
                stdout, _ = self.process.communicate(timeout=subprocess_timeout)
                stdout = stdout.split(b"\n")
                for line in stdout:
                    self.logger.warning("ssh: %s", line.rstrip().decode(encoding="utf-8", errors="replace"))

                try:
                    with open(f'{self.tmpdir}/proxy-stderr') as proxy_err_fd:
                        proxy_error = proxy_err_fd.read().strip()
                    if proxy_error:
                        raise ExecutionError(
                            f"Failed to connect to {self.networkservice.address} with {' '.join(args)}: error from SSH ProxyCommand: {proxy_error}",  # pylint: disable=line-too-long
                            stdout=stdout,
                        )
                except FileNotFoundError:
                    pass

                raise ExecutionError(
                    f"Failed to connect to {self.networkservice.address} with {' '.join(args)}: return code {return_value}",  # pylint: disable=line-too-long
                    stdout=stdout,
                )
        except subprocess.TimeoutExpired:
            raise ExecutionError(
                f"Subprocess timed out [{subprocess_timeout}s] while executing {args}",
            )
        finally:
            if self._get_password() is not None and os.path.exists(pass_file):
                os.remove(pass_file)

        if not os.path.exists(control):
            raise ExecutionError(
                f"no control socket to {self.networkservice.address}"
            )

        self.logger.info('Connected to %s', self.networkservice.address)

        return control

    @Driver.check_active
    @step(args=['cmd'], result=True)
    def run(self, cmd, codec="utf-8", decodeerrors="strict", timeout=None):
        return self._run(cmd, codec=codec, decodeerrors=decodeerrors, timeout=timeout)

    def _run(self, cmd, codec="utf-8", decodeerrors="strict", timeout=None):
        """Execute `cmd` on the target.

        This method runs the specified `cmd` as a command on its target.
        It uses the ssh shell command to run the command and parses the exitcode.
        cmd - command to be run on the target

        returns:
        (stdout, stderr, returncode)
        """
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        complete_cmd = [self._ssh, "-x", *self.ssh_prefix,
                        "-p", str(self.networkservice.port)]
        if username := self._get_username():
            complete_cmd += ["-l", username]
        complete_cmd += [self.networkservice.address] + cmd.split(" ")
        self.logger.debug("Sending command: %s", complete_cmd)
        if self.stderr_merge:
            stderr_pipe = subprocess.STDOUT
        else:
            stderr_pipe = subprocess.PIPE
        try:
            sub = subprocess.Popen(
                complete_cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=stderr_pipe
            )
        except:
            raise ExecutionError(
                f"error executing command: {complete_cmd}"
            )

        stdout, stderr = sub.communicate(timeout=timeout)
        stdout = stdout.decode(codec, decodeerrors).split('\n')
        if stdout[-1] == '':
            stdout.pop()
        if stderr is None:
            stderr = []
        else:
            stderr = stderr.decode(codec, decodeerrors).split('\n')
            stderr.pop()
        return (stdout, stderr, sub.returncode)

    @Driver.check_active
    @step(args=['cmd'])
    @contextlib.contextmanager
    def start_process(self, cmd: str, *, timeout=30):
        """Execute ``cmd`` on the target as a process in a pseudo-terminal (PTY)

        The pseudo-terminal used by SSH merges stdout and stderr into a
        single output stream.

        ``timeout`` specifies the default timeout when reading

        Yields:
            :py:class:`SSHDriverProcess` object for interacting with the remote
            process
        """
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        cmd = f"stty -echo -opost; {cmd}"
        complete_cmd = [self._ssh, "-o", "LogLevel=QUIET", "-x", *self.ssh_prefix,
                        "-p", str(self.networkservice.port)]
        if username := self._get_username():
            complete_cmd += ["-l", username]
        complete_cmd += [self.networkservice.address, "-tt", "--", '/bin/sh -c {}'.format(shlex.quote(cmd))]
        self.logger.debug("Sending command: %s", complete_cmd)

        try:
            sub = pexpect.spawn(complete_cmd[0], complete_cmd[1:], echo=False, timeout=timeout)
        except:
            raise ExecutionError(
                "error executing command: {}".format(complete_cmd)
            )

        with SSHDriverProcess(sub) as p:
            self._processes.append(p)
            try:
                yield p
            finally:
                self._processes.remove(p)

    def interact(self, cmd=None):
        assert cmd is None or isinstance(cmd, list)

        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        complete_cmd = [self._ssh, "-x", *self.ssh_prefix,
                        "-t",
                        self.networkservice.address
                        ]
        if cmd:
            complete_cmd += ["--", *cmd]
        self.logger.debug("Running command: %s", complete_cmd)
        sub = subprocess.Popen(
            complete_cmd,
        )
        return sub.wait()

    @contextlib.contextmanager
    def _forward(self, forward):
        cmd = [self._ssh, *self.ssh_prefix,
               "-O", "forward", forward,
               self.networkservice.address
               ]
        self.logger.debug("Running command: %s", cmd)
        result = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, text=True)
        try:
            yield result.stdout
        finally:
            cmd = [self._ssh, *self.ssh_prefix,
                   "-O", "cancel", forward,
                   self.networkservice.address
                   ]
            self.logger.debug("Running command: %s", cmd)
            # Master socket may have been cleaned up already, so don't bother
            # the user with an error message
            subprocess.run(cmd, stderr=subprocess.DEVNULL)

    @Driver.check_active
    @contextlib.contextmanager
    def local_forward(self, remote_port, *, local_port=0):
        """Forward a local port to a remote port on the target

        A context manager that keeps a local port forwarded to a remote port as
        long as the context remains valid. A connection can be made to the
        returned port on localhost and it will be forwarded to the remote port
        on the target device

        usage:
            with ssh.local_forward(8080) as local_port:
                # Use localhost:local_port here to connect to port 8080 on the
                # target

        returns:
        local_port
        """
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        # OpenSSH does not support dynamic port allocation for local forwards.
        if local_port == 0:
            local_port = get_free_port()

        forward = f"-L{local_port:d}:localhost:{remote_port:d}"
        with self._forward(forward):
            yield local_port

    @Driver.check_active
    @contextlib.contextmanager
    def forward_local_port(self, remoteport, localport=None):
        warnings.warn(
            "SSHDriver.forward_local_port() is deprecated, use local_forward() instead",
            DeprecationWarning,
            stacklevel=3,
        )
        local_port = 0 if localport is None else localport
        with self.local_forward(remoteport, local_port=local_port) as local_port:
            yield local_port

    @Driver.check_active
    @contextlib.contextmanager
    def remote_forward(self, local_port, *, remote_port=0):
        """Forward a remote port on the target to a local port

        A context manager that keeps a remote port forwarded to a local port as
        long as the context remains valid. Connections to the returned port on
        the target device are forwarded to the local port on localhost.

        usage:
            with ssh.remote_forward(8081, remote_port=8080) as remote_port:
                # Connections to port 8080 on the target will be redirected to
                # localhost:8081

        returns:
        remote_port
        """
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        forward = f"-R{remote_port:d}:localhost:{local_port:d}"
        with self._forward(forward) as stdout:
            if remote_port == 0:
                remote_port = int(stdout.strip())
            yield remote_port

    @Driver.check_active
    @contextlib.contextmanager
    def forward_remote_port(self, remoteport, localport):
        warnings.warn(
            "SSHDriver.forward_remote_port() is deprecated, use remote_forward() instead",
            DeprecationWarning,
            stacklevel=3,
        )
        with self.remote_forward(localport, remote_port=remoteport):
            yield

    @Driver.check_active
    @contextlib.contextmanager
    def forward_unix_socket(self, unixsocket, localport=None):
        """Forward a unix socket on the target to a local port

        A context manager that keeps a unix socket forwarded to a local port as
        long as the context remains valid. A connection can be made to the
        remote socket on the target device will be forwarded to the returned
        local port on localhost

        usage:
            with ssh.forward_unix_socket("/run/docker.sock") as localport:
                # Use localhost:localport here to connect to the socket on the
                # target

        returns:
        localport
        """
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        if localport is None:
            localport = get_free_port()

        forward = f"-L{localport:d}:{unixsocket:s}"
        with self._forward(forward):
            yield localport

    @Driver.check_active
    @step(args=['src', 'dst'])
    def scp(self, *, src, dst):
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        if src.startswith(':') == dst.startswith(':'):
            raise ValueError("Either source or destination must be remote (start with :)")
        if src.startswith(':'):
            src = '_' + src
        if dst.startswith(':'):
            dst = '_' + dst

        complete_cmd = [self._scp,
                "-S", self._ssh,
                "-F", "none",
                "-o", f"ControlPath={self.control.replace('%', '%%')}",
                src, dst,
        ]

        if self.explicit_sftp_mode and self._scp_supports_explicit_sftp_mode():
            complete_cmd.insert(1, "-s")
        if self.explicit_scp_mode and self._scp_supports_explicit_scp_mode():
            complete_cmd.insert(1, "-O")

        self.logger.info("Running command: %s", complete_cmd)
        sub = subprocess.Popen(
            complete_cmd,
        )
        return sub.wait()

    @Driver.check_active
    @step(args=['src', 'dst', 'extra'])
    def rsync(self, *, src, dst, extra=[]):
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        if src.startswith(':') == dst.startswith(':'):
            raise ValueError("Either source or destination must be remote (start with :)")
        if src.startswith(':'):
            src = '_' + src
        if dst.startswith(':'):
            dst = '_' + dst

        ssh_cmd = [self._ssh,
                "-F", "none",
                "-o", f"ControlPath={self.control.replace('%', '%%')}",
        ]

        complete_cmd = [self._rsync,
                "-v",
                f"--rsh={' '.join(ssh_cmd)}",
                "-rlpt",  # --recursive --links --perms --times
                "--one-file-system",
                "--progress",
                *extra,
                src, dst,
        ]
        self.logger.info("Running command: %s", complete_cmd)
        sub = subprocess.Popen(
            complete_cmd,
        )
        return sub.wait()

    # development remote mounting/unmounting options will require:
    # - an sshd running on the client host
    # - the target able to authenticate to that sshd (e.g. via an SSH key)
    # - sshfs available on the target
    @Driver.check_active
    @step(args=['path', 'mountpoint'])
    def sshfs(self, *, path=None, mountpoint=None, mount=False, unmount=False):
        """
        Mount a remote path from the target to a local mountpoint using sshfs.

        A leading ':' marks which side is remote:
        'sshfs :/path/on/target /local/mountpoint' exports the target
        directory locally, while 'sshfs /local/path :/path/on/target' exports
        the local directory to the target (a reverse mount).

        By default the mount blocks until it is interrupted (CTRL-C).
        With mount=True sshfs puts itself into the background instead, so the
        mount outlives this process and is torn down later via unmount=True.
        Reverse mounts always use the background form.
        """
        if mountpoint is None:
            raise ExecutionError("No mountpoint given")

        # a mountpoint with a leading ':' is a path on the target
        mount_is_remote = mountpoint.startswith(':')

        if unmount:
            if mount_is_remote:
                self._sshfs_unmount_remote(mountpoint.lstrip(':'))
                return

            if not os.path.ismount(mountpoint):
                self.logger.info("Skipping, %s is not a mountpoint.", mountpoint)
                return

            self.logger.info("Unmounting %s", mountpoint)
            result = subprocess.run([self._fusermount, "-u", mountpoint], capture_output=True, text=True)
            if result.returncode != 0:
                raise ExecutionError(f"error unmounting {mountpoint}: {result.stderr.strip()}")
            return

        if not path:
            raise ExecutionError("Remote path is required for mounting")

        if mount_is_remote:
            if not mount:
                raise ExecutionError("Remote mountpoints require the --mount flag.")
            self._sshfs_mount_remote(path, mountpoint.lstrip(':'))
            return

        # don't be picky about an added ':' prefix on the remote path
        path = path.lstrip(':')

        if os.path.ismount(mountpoint):
            self.logger.info("Destination %s is already mounted. Skipping", mountpoint)
            return

        if mount:
            # daemonized mount: sshfs returns once the mount is active,
            # reconnect and keepalive options let it survive network blips
            remote_src = f"{self._get_username()}@{self.networkservice.address}:{path}"
            complete_cmd = [self._sshfs, "-p", str(self.networkservice.port),
                            "-o", "reconnect,ServerAliveInterval=15,ServerAliveCountMax=3",
                            remote_src, mountpoint]
            self.logger.debug("Running command: %s", complete_cmd)
            result = subprocess.run(complete_cmd, capture_output=True, text=True)
            if result.returncode != 0:
                raise ExecutionError(f"error mounting {remote_src}: {result.stderr.strip()}")
            self.logger.info("SSHFS mounted in background: %s (unmount manually)", mountpoint)
            return

        # blocking mount via the driver's controlmaster
        if not self._check_keepalive():
            raise ExecutionError("Keepalive no longer running")

        complete_cmd = [self._sshfs,
                "-F", "none",
                "-f",
                "-o", f"ControlPath={self.control.replace('%', '%%')}",
                f":{path}",
                mountpoint,
        ]

        self.logger.debug("Running command: %s", complete_cmd)
        sub = subprocess.Popen(
            complete_cmd,
        )
        try:
            sub.wait(1)
            raise ExecutionError(
                f"error executing command: {complete_cmd}"
            )
        except subprocess.TimeoutExpired:  # still running
            self.logger.info("Started SSHFS on %s. Press CTRL-C to stop.", mountpoint)

        sub.wait()

    @cached_property
    def _sshfs_control(self):
        # Dedicated control socket for the reverse tunnel used by remote
        # mounts. It uses a well-known path so a later sshfs --unmount
        # invocation can find it, and it outlives the process which
        # established the mount, just like the mount itself does.
        address = self.networkservice.address.replace(':', '_')
        return os.path.join(tempfile.gettempdir(), f"labgrid-sshfs-{self._get_username()}-{address}")

    def _sshfs_tunnel_cmd(self, *args):
        # the driver's SSH options, but without the main controlmaster
        # option ("-o ControlPath=..."): the tunnel uses its own socket
        opts = self.ssh_prefix[:-2] if self.control else list(self.ssh_prefix)
        return [self._ssh, *opts,
                "-S", self._sshfs_control,
                "-p", str(self.networkservice.port),
                *args,
                "-l", self._get_username(),
                self.networkservice.address]

    def _sshfs_start_tunnel(self):
        """
        Ensure the dedicated sshfs controlmaster is running and forward a port
        on the target back to the local SSH server.

        Returns: the port on the target which is forwarded to localhost:22
        """
        if subprocess.run(self._sshfs_tunnel_cmd("-O", "check"), stderr=subprocess.DEVNULL).returncode != 0:
            # ControlPersist keeps this master (and with it the tunnel and
            # everything mounted through it) alive when this process exits
            start = self._sshfs_tunnel_cmd("-o", "ControlMaster=yes",
                                           "-o", "ControlPersist=yes",
                                           "-o", "ServerAliveInterval=15",
                                           "-f", "-N")
            try:
                subprocess.run(start, check=True)
            except subprocess.CalledProcessError as e:
                raise ExecutionError(f"Could not start SSH tunnel to {self.networkservice.address}") from e

        result = subprocess.run(self._sshfs_tunnel_cmd("-O", "forward", "-R0:localhost:22"),
                                capture_output=True, text=True)
        if result.returncode != 0:
            raise ExecutionError(f"Could not forward local SSH port to {self.networkservice.address}: {result.stderr.strip()}")
        return int(result.stdout.strip())

    def _sshfs_stop_tunnel(self):
        # close tunnel and master; ignore errors, e.g. when it is gone already
        subprocess.run(self._sshfs_tunnel_cmd("-O", "exit"), stderr=subprocess.DEVNULL)

    def _sshfs_mount_remote(self, path, remote_mountpoint):
        """
        Export a local path to a mountpoint on the target.

        sshfs runs on the target and mounts the local path through a reverse
        port forward back to the local SSH server, so only the established
        SSH direction (client -> target) needs to be routable.
        """
        # local path
        local_path = os.path.abspath(path)
        if not os.path.isdir(local_path):
            raise ExecutionError(f"Local path '{path}' is not an existing directory")

        # remote mountpoint: absolute, writable and not mounted yet
        quoted = shlex.quote(remote_mountpoint)
        res, stderr, ret = self.run(f"cd / && test -d {quoted} ; echo $?")
        if res[0] != '0':
            raise ExecutionError(f"Remote mountpoint {remote_mountpoint} is not a valid absolute path")

        res, stderr, ret = self.run(f"test -r {quoted} -a -w {quoted} ; echo $?")
        if res[0] != '0':
            raise ExecutionError(f"Permission denied: user '{self._get_username()}' cannot access '{remote_mountpoint}'")

        # - check if remote mountpoint is already mounted
        res, stderr, ret = self.run(f"grep -qs ' {quoted} ' /proc/mounts ; echo $?")
        if res[0] == '0':
            self.logger.info("Remote destination %s is already mounted. Skipping", remote_mountpoint)
            return

        port = self._sshfs_start_tunnel()
        local_user = os.environ.get("USER") or getpass.getuser()
        source = shlex.quote(f"{local_user}@localhost:{local_path}")
        # StrictHostKeyChecking=accept-new: sshfs has no terminal to ask for
        # the client host key and the forwarded port changes on every mount
        _, stderr, ret = self.run(f"sshfs -p {port:d} -o reconnect,ServerAliveInterval=15,StrictHostKeyChecking=accept-new {source} {quoted}")
        if ret != 0:
            self._sshfs_stop_tunnel()
            raise ExecutionError(f"Failed to mount {local_path} on {remote_mountpoint}: {' '.join(stderr).strip()}")
        self.logger.info("SSHFS mounted on target: %s -> %s (unmount manually)", local_path, remote_mountpoint)

    def _sshfs_unmount_remote(self, remote_mountpoint):
        self.logger.info("Unmounting remote %s", remote_mountpoint)
        quoted = shlex.quote(remote_mountpoint)
        res, stderr, ret = self.run(f"grep -qs ' {quoted} ' /proc/mounts ; echo $?")
        if res[0] != '0':
            self.logger.info("Skipping, %s is not a mountpoint on target", remote_mountpoint)
        else:
            # sshfs >= 3.x has no "-u" option, unmount via FUSE instead
            _, stderr, ret = self.run(f"fusermount -u {quoted}")
            if ret != 0:
                raise ExecutionError(f"Failed to unmount {remote_mountpoint}: {' '.join(stderr).strip()}")
        self._sshfs_stop_tunnel()

    def get_status(self):
        """The SSHDriver is always connected, return 1"""
        return 1

    @cached_property
    def _ssh_version(self):
        version = subprocess.run([self._ssh, "-V"], capture_output=True, text=True)
        version = re.match(r"^OpenSSH_(\d+)\.(\d+)", version.stderr)
        return tuple(int(x) for x in version.groups())

    def _scp_supports_explicit_sftp_mode(self):
        major, minor = self._ssh_version

        # OpenSSH >= 8.6 supports explicitly using the SFTP protocol via -s
        if major == 8 and minor >= 6:
            return True
        # OpenSSH >= 9.0 default to the SFTP protocol
        if major >= 9:
            return False
        raise Exception(f"OpenSSH version {major}.{minor} does not support explicit SFTP mode")

    def _scp_supports_explicit_scp_mode(self):
        major, minor = self._ssh_version

        # OpenSSH >= 9.0 default to the SFTP protocol
        if major >= 9:
            return True
        raise Exception(f"OpenSSH version {major}.{minor} does not support explicit SCP mode")

    @Driver.check_active
    @step(args=['filename', 'remotepath'])
    def put(self, filename, remotepath=''):
        destination = f"{self.networkservice.address}:{remotepath}"
        if username := self._get_username():
            destination = f"{username}@{destination}"

        transfer_cmd = [
            self._scp,
            "-S", self._ssh,
            *self.ssh_prefix,
            "-P", str(self.networkservice.port),
            "-r",
            filename,
            destination
            ]

        if self.explicit_sftp_mode and self._scp_supports_explicit_sftp_mode():
            transfer_cmd.insert(1, "-s")
        if self.explicit_scp_mode and self._scp_supports_explicit_scp_mode():
            transfer_cmd.insert(1, "-O")

        try:
            sub = subprocess.call(
                transfer_cmd
            )  #, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except:
            raise ExecutionError(
                f"error executing command: {transfer_cmd}"
            )
        if sub != 0:
            raise ExecutionError(
                f"error executing command: {transfer_cmd}"
            )

    @Driver.check_active
    @step(args=['filename', 'destination'])
    def get(self, filename, destination="."):
        source = f"{self.networkservice.address}:{filename}"
        if username := self._get_username():
            source = f"{username}@{source}"

        transfer_cmd = [
            self._scp,
            "-S", self._ssh,
            *self.ssh_prefix,
            "-P", str(self.networkservice.port),
            "-r",
            source,
            destination
            ]

        if self.explicit_sftp_mode and self._scp_supports_explicit_sftp_mode():
            transfer_cmd.insert(1, "-s")
        if self.explicit_scp_mode and self._scp_supports_explicit_scp_mode():
            transfer_cmd.insert(1, "-O")

        try:
            sub = subprocess.call(
                transfer_cmd
            )  #, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except:
            raise ExecutionError(
                f"error executing command: {transfer_cmd}"
            )
        if sub != 0:
            raise ExecutionError(
                f"error executing command: {transfer_cmd}"
            )

    def _cleanup_own_master(self):
        """Exit the controlmaster and delete the tmpdir"""
        complete_cmd = [self._ssh, "-x", "-o", f"ControlPath={self.control.replace('%', '%%')}", "-O", "exit", "-p", str(self.networkservice.port)]  # pylint: disable=line-too-long
        if username := self._get_username():
            complete_cmd += ["-l", username]
        complete_cmd += [self.networkservice.address]
        res = subprocess.call(
            complete_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        if res != 0:
            self.logger.info("Socket already closed")

        self.process.communicate()

        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _start_keepalive(self):
        """Starts a keepalive connection via the own or external master."""
        args = [self._ssh, *self.ssh_prefix]
        if username := self._get_username():
            args += ["-l", username]
        args += [self.networkservice.address, "cat"]

        assert self._keepalive is None
        self._keepalive = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            encoding="utf-8",
        )

        self.logger.debug('Started keepalive for %s', self.networkservice.address)

    def _check_keepalive(self):
        return self._keepalive.poll() is None

    def _stop_keepalive(self):
        assert self._keepalive is not None

        self.logger.debug('Stopping keepalive for %s', self.networkservice.address)

        stdout = None
        try:
            stdout, _ = self._keepalive.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            self._keepalive.kill()
            try:
                # Try again to get output
                stdout, _ = self._keepalive.communicate(timeout=60)
            except subprocess.TimeoutExpired:
                self.logger.warning("ssh keepalive for %s timed out during termination", self.networkservice.address)
        finally:
            self._keepalive = None

        if stdout:
            for line in stdout.splitlines():
                self.logger.warning("Keepalive %s: %s", self.networkservice.address, line)
