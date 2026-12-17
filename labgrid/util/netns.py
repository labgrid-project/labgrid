import contextlib
import errno
import functools
import json
import logging
import os
import random
import socket
import string
import subprocess
import sys
import tempfile

from . import get_free_port
from .agent import py2s, s2py
from .helper import processwrapper


class NSSocket(socket.socket):
    """
    Proxy class for sockets from a different netns.

    There are certain socket operations that must be called in the network
    namespace to work properly. Instead of making custom wrappers for thes in
    the NetNamespace object, the NSSocket class derives from ``socket.socket``,
    but transparently redirects applicable socket calls into the namespace.
    This relies on the namespace tracking a mirror socket file descriptor for
    each created NSSocket, and when NSSocket forwards calls into the network
    namespace, it performs the operation on the mirror socket. This works
    because multiple file descriptors can refer to the same actual socket, even
    in different namespaces.
    """

    # __init__ must socket.socket() constructor, due to the way python uses it
    # internally. _attach_remote_sock() can be used after the socket is created
    # to attach the remote socket ID
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.__sockid = None
        self.__netns = None

    def _attach_remote_sock(self, sockid, netns):
        self.__sockid = sockid
        self.__netns = netns

        if sockid:
            self.__forward_function("connect")
            self.__forward_function("connect_ex")
            self.__forward_function("bind")

        return self

    def __close_remote_sock(self):
        if self.__sockid:
            self.__netns.socket_close(self.__sockid)
            self.__sockid = None

    def __forward_function(self, name):
        def wrap(*args, **kwargs):
            return self.__netns_call(name, args, kwargs)

        setattr(self, name, wrap)

    def __netns_call(self, func, args, kwargs):
        if not self.__sockid:
            raise OSError(errno.EBADF, os.strerror(errno.EBADF))

        err, ret = self.__netns.socket_call(self.__sockid, func, py2s(args), py2s(kwargs))
        if err != 0:
            raise OSError(*err)

        # Unpickling untrusted data is generally unsafe. This is safe ONLY because "socket_call" is
        # always issued against the local agent whose output is trusted.
        return s2py(ret)

    def close(self):
        self.__close_remote_sock()
        return super().close()

    def detach(self):
        # NOTE: The detached file descriptor no longer forwards API to the
        # namespace
        self.__close_remote_sock()
        return super().detach()

    def dup(self):
        if self.__sockid:
            ret, fd = self.__netns.socket_dup(self.__sockid)
            if "error" in ret:
                raise OSError(*ret["error"])

            s = self.__class__(fileno=fd)._attach_remote_sock(ret["id"], self.__netns)
            s.settimeout(self.gettimeout())
            return s
        else:
            return super().dup()


class NetNamespace:
    @classmethod
    def create(cls, agentwrapper, mac_address=None):
        netns = agentwrapper.load("netns")
        netns.unshare()
        netns.create_tun(address=mac_address)
        return cls(netns)

    def __init__(self, agent):
        self.logger = logging.getLogger(self.__class__.__name__)
        self._agent = agent

    @functools.cached_property
    def prefix(self):
        return self._agent.get_prefix()

    @functools.cached_property
    def intf(self):
        return self._agent.get_intf()

    def ifindex(self):
        links = self.get_links()
        for intf in links:
            if intf["ifname"] == self.intf:
                return intf["ifindex"]
        raise KeyError(f"Interface {self.intf} not found")

    def get_links(self):
        return self._agent.get_links()

    def _get_cmd(self, command):
        if isinstance(command, str):
            return self.prefix + ["--wd=" + os.getcwd(), "--", "/bin/sh", "-c", command]
        return self.prefix + ["--wd=" + os.getcwd(), "--"] + command

    def run(self, command, **kwargs):
        cmd = self._get_cmd(command)
        self.logger.debug("Running %s", cmd)
        return subprocess.run(cmd, **kwargs)

    def Popen(self, command, **kwargs):
        cmd = self._get_cmd(command)
        self.logger.debug("Popen %s", cmd)
        return subprocess.Popen(cmd, **kwargs)

    @contextlib.contextmanager
    def _create_script(self, script):
        with tempfile.NamedTemporaryFile("w") as s:
            s.write(script)
            s.flush()

            yield [sys.executable, s.name]

    def run_script(self, script, script_args=[], **kwargs):
        with self._create_script(script) as command:
            return self.run(command + script_args, **kwargs)

    @contextlib.contextmanager
    def Popen_script(self, script, script_args=[], **kwargs):
        with self._create_script(script) as command:
            with self.Popen(command + script_args, **kwargs) as p:
                yield p

    def socket(self, *args, **kwargs):
        ret, fd = self._agent.create_socket(*args, **kwargs)
        if "error" in ret:
            raise OSError(*ret["error"])
        return NSSocket(fileno=fd)._attach_remote_sock(ret["id"], self._agent)

    def getaddrinfo(self, *args, **kwargs):
        err, result = self._agent.getaddrinfo(*args, **kwargs)
        if err:
            raise OSError(*err)
        return result

    @contextlib.contextmanager
    def _microsocks_proxy(self, port=1080):
        password = "".join(random.choice(string.ascii_letters + string.digits) for i in range(10))

        with self.Popen(
            ["microsocks", "-u", "labgrid", "-P", password, "-i", "127.0.0.1", "-p", str(port)],
        ) as proxy:
            try:
                yield password
            finally:
                proxy.terminate()

    @contextlib.contextmanager
    def socks_proxy(self):
        port = get_free_port()

        with contextlib.ExitStack() as stack:
            password = stack.enter_context(self._microsocks_proxy())
            s = stack.enter_context(socket.socket())
            s.bind(("127.0.0.1", port))
            s.listen()
            socat = stack.enter_context(
                self.Popen(
                    ["socat", f"ACCEPT-FD:{s.fileno()},fork", "TCP4:127.0.0.1:1080"],
                    pass_fds=(s.fileno(),),
                )
            )
            stack.callback(lambda: socat.terminate())
            s.close()
            yield (port, password)


class DefaultNetNamespace(NetNamespace):
    """
    A NetNamespace object representing the default network namespace.

    This can be used in situations where a network namespace is expected, but
    the actual operations should be performed in the default namespace.

    The interface defaults to loopback and can be selected with ``intf`` at
    initialization.  No interfaces are created or configured.
    """

    def __init__(self, intf="lo"):
        super().__init__(None)
        self.intf = intf
        self.prefix = []

    def get_links(self):
        return json.loads(processwrapper.check_output(["ip", "-j", "link"]))

    def _get_cmd(self, command):
        if isinstance(command, str):
            return ["/bin/sh", "-c", command]
        return command

    def socket(self, *args, **kwargs):
        return socket.socket(*args, **kwargs)

    def getaddrinfo(self, *args, **kwargs):
        return socket.getaddrinfo(*args, **kwargs)

    @contextlib.contextmanager
    def socks_proxy(self):
        port = get_free_port()
        with self._microsocks_proxy(port) as password:
            yield (port, password)
