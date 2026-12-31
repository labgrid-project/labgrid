import contextlib
from itertools import chain

import attr

from ..factory import target_factory
from ..protocol import BootstrapProtocol, DebugProtocol
from ..resource.common import NetworkResource
from ..step import step
from ..util.agentwrapper import AgentWrapper
from ..util.helper import processwrapper
from ..util.managedfile import ManagedFile
from ..util.proxy import proxymanager
from .common import Driver
from .exception import ExecutionError


@attr.s(eq=False)
class OpenOCDBaseDriver(Driver):
    bindings = {
        "interface": {
            "AlteraUSBBlaster",
            "NetworkAlteraUSBBlaster",
            "USBDebugger",
            "NetworkUSBDebugger",
        },
    }

    config = attr.ib(
        default=attr.Factory(list), validator=attr.validators.optional(attr.validators.instance_of((str, list)))
    )
    search = attr.ib(
        default=attr.Factory(list), validator=attr.validators.optional(attr.validators.instance_of((str, list)))
    )
    interface_config = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    board_config = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()

        # FIXME make sure we always have an environment or config
        if self.target.env:
            self.tool = self.target.env.config.get_tool("openocd")
            self.config = self.target.env.config.resolve_path_str_or_list(self.config)
            self.search = self.target.env.config.resolve_path_str_or_list(self.search)
        else:
            self.tool = "openocd"
            if isinstance(self.config, str):
                self.config = [self.config]
            if isinstance(self.search, str):
                self.search = [self.search]

    def _get_usb_path_cmd(self):
        # OpenOCD supports "adapter usb location" since a1b308ab, released with 0.11.0-rc1
        return ["--command", f'adapter usb location "{self.interface.path}"']

    def _get_command(self, commands: list, *, ports=None):
        ports = ports or {}

        cmd = [self.tool]
        cmd += chain.from_iterable(("--search", path) for path in self.search)
        cmd += self._get_usb_path_cmd()
        for service in ("gdb", "telnet", "tcl"):
            cmd += ["--command", f"{service}_port {ports.get(service, 'disabled')}"]

        managed_configs = []
        for config in self.config:
            mconfig = ManagedFile(config, self.interface)
            mconfig.sync_to_resource()
            managed_configs.append(mconfig)

        if self.interface_config:
            cmd.append("--file")
            cmd.append(f"interface/{self.interface_config}")

        if self.board_config:
            cmd.append("--file")
            cmd.append(f"board/{self.board_config}")

        for mconfig in managed_configs:
            cmd.append("--file")
            cmd.append(mconfig.get_remote_path())

        cmd += chain.from_iterable(("--command", f"{command}") for command in commands)
        return cmd


@target_factory.reg_driver
@attr.s(eq=False)
class OpenOCDDriver(OpenOCDBaseDriver, BootstrapProtocol):
    image = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(str)))
    load_commands = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(list)))

    def _run_commands(self, commands: list):
        cmd = self._get_command(commands)
        processwrapper.check_output(self.interface.wrap_command(cmd), print_on_silent_log=True)

    @Driver.check_active
    @step(args=["filename"])
    def load(self, filename=None):
        if filename is None and self.image is not None:
            filename = self.target.env.config.get_image_path(self.image)
        mf = ManagedFile(filename, self.interface)
        mf.sync_to_resource()

        if self.load_commands is None:
            commands = [
                "init",
                f"bootstrap {mf.get_remote_path()}",
                "shutdown",
            ]
        else:
            commands = [c.format(filename=mf.get_remote_path()) for c in self.load_commands]

        self._run_commands(commands)

    @Driver.check_active
    @step(args=["commands"])
    def execute(self, commands: list):
        self._run_commands(commands)


@target_factory.reg_driver
@attr.s(eq=False)
class OpenOCDDebugDriver(OpenOCDBaseDriver, DebugProtocol):
    debug_commands = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(list)))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self._debug_wrapper = None
        self._debug_forwards = contextlib.ExitStack()

    def on_deactivate(self):
        self._cleanup()

    def _forward_debug_port(self, port, local_port):
        if not isinstance(self.interface, NetworkResource):
            return port
        return self._debug_forwards.enter_context(
            proxymanager.local_forward(self.interface, "localhost", port, local_port=local_port or 0)
        )

    def _cleanup(self):
        with contextlib.suppress(Exception):
            self._debug_forwards.close()

        if self._debug_wrapper is not None:
            with contextlib.suppress(Exception):
                for line in self._debug_wrapper.load("openocd").stop():
                    self.logger.info("%s", line)
                self._debug_wrapper.close()
            self._debug_wrapper = None

    @Driver.check_active
    @step(args=["services"], result=True)
    def start(self, services=None):
        if services is None:
            services = {"gdb": None}
        if not isinstance(services, dict) or not services or not set(services) <= {"gdb", "telnet", "tcl"}:
            raise ValueError("services must be a dict with keys of gdb, telnet, tcl")
        if self._debug_wrapper is not None:
            raise ExecutionError("OpenOCD debug server is already running")

        remote = isinstance(self.interface, NetworkResource)
        cmd = self._get_command(
            self.debug_commands or [],
            ports={service: 0 if remote or port is None else port for service, port in services.items()},
        )
        try:
            self._debug_wrapper = AgentWrapper(self.interface.host if remote else None)
            result = self._debug_wrapper.load("openocd").start(cmd, list(services))
            if "error" in result:
                output = result["output"]
                raise ExecutionError("\n".join([result["error"]] + output[-10:]), stderr=output)
            for line in result["output"]:
                self.logger.info("%s", line)
            return {
                service: [
                    self._forward_debug_port(port, local_port + index if local_port else None)
                    for index, port in enumerate(result["ports"][service])
                ]
                for service, local_port in services.items()
            }
        except BaseException:
            self._cleanup()
            raise

    @Driver.check_active
    @step()
    def stop(self):
        self._cleanup()

    @Driver.check_active
    def get_status(self):
        if self._debug_wrapper is None or self._debug_wrapper.agent.poll() is not None:
            return False
        return self._debug_wrapper.load("openocd").get_status()
