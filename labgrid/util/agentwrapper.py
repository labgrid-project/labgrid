import base64
import hashlib
import json
import os.path
import socket
import subprocess
import sys
import traceback
import logging

from .ssh import sshmanager


def b2s(b):
    return base64.b85encode(b).decode("ascii")


def s2b(s):
    return base64.b85decode(s.encode("ascii"))


class AgentError(Exception):
    pass


class AgentException(Exception):
    pass


class MethodProxy:
    def __init__(self, wrapper, name):
        self.wrapper = wrapper
        self.name = name

    def __call__(self, *args, **kwargs):
        return self.wrapper.call(self.name, *args, **kwargs)


class ModuleProxy:
    def __init__(self, wrapper, name):
        self.wrapper = wrapper
        self.name = name

    def __getattr__(self, name):
        return MethodProxy(self.wrapper, f"{self.name}.{name}")


class AgentWrapper:
    def __init__(self, host=None):
        self.agent = None
        self.host = host
        self.loaded = {}
        self.logger = logging.getLogger(f"ResourceExport({host})")
        self.fdpass = None

        agent = os.path.join(os.path.abspath(os.path.dirname(__file__)), "agent.py")
        agent_prefix = os.environ.get("LG_AGENT_PREFIX", "")
        if host:
            # copy agent.py and run via ssh
            with open(agent, "rb") as agent_fd:
                agent_data = agent_fd.read()
            agent_hash = hashlib.sha256(agent_data).hexdigest()
            agent_remote = os.path.join(agent_prefix, f".labgrid_agent_{agent_hash}.py")
            ssh = sshmanager.get(host)
            ssh.put_file(agent, agent_remote, quiet=True)
            _, _, which = ssh.run("which labgrid-python3")
            agent_python = "labgrid-python3" if not which else "python3"
            if agent_python == "python3":
                self.logger.debug(
                    "labgrid-python3 on %s not found, using python3 which requires system installed python modules for agents",
                    host,
                )
            self.agent = subprocess.Popen(
                ssh.get_prefix() + ["--", agent_python, agent_remote],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                start_new_session=True,
            )
        else:
            # run locally
            self.fdpass, remote_fdpass = socket.socketpair()
            with remote_fdpass:
                env = os.environ.copy()
                env["LG_FDPASS"] = str(remote_fdpass.fileno())
                self.agent = subprocess.Popen(
                    [sys.executable, agent],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    env=env,
                    start_new_session=True,
                    pass_fds=(remote_fdpass.fileno(),),
                )

    def __del__(self):
        self.close()

    def __getattr__(self, name):
        return MethodProxy(self, name)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def call(self, method, *args, **kwargs):
        if self.agent is None:
            raise AgentError(f"agent for {self._describe_host()} is closed")
        request = {
            "method": method,
            "args": args,
            "kwargs": kwargs,
        }
        request = json.dumps(request)
        request = request.encode("ASCII")
        try:
            self.agent.stdin.write(request + b"\n")
            self.agent.stdin.flush()
            response = self.agent.stdout.readline()
        except BrokenPipeError:
            response = b""
        if not response:
            returncode = self._reap()
            raise AgentError(f"agent for {self._describe_host()} exited unexpectedly (exit code {returncode})")
        response = response.decode("ASCII")
        response = json.loads(response)
        if "result" in response:
            if response.get("fdpass"):
                _, fds, _, _ = socket.recv_fds(self.fdpass, 1, 1)
                return (response["result"], fds[0])
            else:
                return response["result"]
        elif "exception" in response:
            e = response["exception"]
            # work around BaseException repr change
            # https://bugs.python.org/issue30399
            if e[-2:] == ",)":
                e = e[:-2] + ")"
            self.logger.debug("Traceback from agent (most recent call last) for %s:", e)
            for line in "".join(traceback.format_list(response["tb"])).splitlines():
                self.logger.debug(line)
            raise AgentException(e)
        elif "error" in response:
            self._reap()
            raise AgentError(response["error"])

        raise AgentError(f"unknown response from agent: {response}")

    def load(self, name, path=None):
        if name in self.loaded:
            return self.loaded[name]

        if path is None:
            path = os.path.join(os.path.abspath(os.path.dirname(__file__)), "agents")

        filename = os.path.join(path, f"{name}.py")
        with open(filename, "r") as source_fd:
            source = source_fd.read()

        # a local agent runs the very same file, so let it use the real filename
        self.call("load", name, source, filename if self.host is None else None)

        proxy = ModuleProxy(self, name)
        self.loaded[name] = proxy
        return proxy

    def _describe_host(self):
        return self.host or "local host"

    def _reap(self):
        """Wait for the agent process to exit and forget about it."""
        agent, self.agent = self.agent, None
        agent.communicate()
        if self.fdpass is not None:
            self.fdpass.close()
            self.fdpass = None
        return agent.returncode

    def close(self):
        if self.agent is None:
            return
        request = {
            "close": True,
        }
        request = json.dumps(request)
        request = request.encode("ASCII")
        try:
            self.agent.stdin.write(request + b"\n")
            self.agent.stdin.flush()
        except BrokenPipeError:
            pass
        self._reap()
