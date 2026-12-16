"""Drivers to flash and reset NXP robotics MCU targets over a debug probe.

These targets differ from the usual i.MX MPU boards in two important ways:

* They are not bootstrapped with uuu/SDP over USB. Firmware is written through
  an on-board or external debug probe (typically an NXP MCU-Link / CMSIS-DAP,
  optionally a SEGGER J-Link when driven through pyOCD).
* Images are written to absolute flash addresses, so a bootloader plus
  application layout needs one load per image.

Two tools are used by the NXP Robotics SDK:

``LinkServer`` (see `LinkServerDriver`)
    Used for MR-MCXN-T1 (MCXN947, Zephyr + MCUboot) and MR-VMU-Tropic
    (i.MX RT1064, PX4/NuttX). For example::

        LinkServer flash MCXN947 load --addr 0x10000000 mcuboot.bin
        LinkServer flash MCXN947 load --addr 0x10014000 zephyr.signed.bin

        LinkServer flash MIMXRT1064xxxxA:EVK-MIMXRT1064 load \\
            --addr 0x70000000 nxp_mr-tropic_bootloader.bin
        LinkServer flash MIMXRT1064xxxxA:EVK-MIMXRT1064 load \\
            --addr 0x70020000 nxp_mr-tropic_default.bin

    Note that ``LinkServer flash`` has no remote mode, so it has to run on the
    host physically wired to the board. With labgrid this is the exporter, and
    the driver runs the command there via the resource's command prefix.

``pyocd`` (see `PyOCDFlashDriver`)
    Used for the MR-NavQ95 Cortex-M (M7) RTOS firmware in NOR flash::

        pyocd flash -t mimx95_cm7_mx25um --base-address 0x28020000 \\
            nxp_imx95_default.mcuboot.bin -f 10m

    The i.MX95 targets require the NXP-Robotics pyOCD fork. Writing to NOR is
    not fully stable, so the driver can retry the command (see ``retries``).

Boards like MR-VMU-Tropic and the MR-MCXN-T1 shields expose only an OTG/serial
console and the debug probe, with no controllable power outlet, so a probe
reset is the closest available equivalent of a power cycle.
"""

import logging
import os
import shlex

import attr

from ..factory import target_factory
from ..protocol import ResetProtocol
from ..resource.common import NetworkResource
from ..step import step
from ..util.helper import processwrapper
from ..util.managedfile import ManagedFile
from ..util.ssh import sshmanager
from .common import Driver
from .exception import ExecutionError


def find_board_config(place_name):
    """Return the Config of a place's board config file, or None.

    The paths follow the ``labgrid-config/boards/<place>_remote.yaml``
    convention (see ``labgrid.config.board_config_candidates``). This lets a
    driver pick up its settings even when it was created without an
    environment, for example by ``labgrid-client`` without ``-c``/``LG_ENV``.
    """

    if not place_name:
        return None

    # avoid a circular import at module load
    from ..config import Config, board_config_candidates

    for path in board_config_candidates(place_name):
        if not os.path.isfile(path):
            continue
        try:
            config = Config(path)
            logging.getLogger("MCUProbeDriver").info("using board config %s", path)
            return config
        except Exception as e:  # pylint: disable=broad-except
            logging.getLogger("MCUProbeDriver").warning(
                "failed to load board config %s: %s", path, e
            )

    return None


@attr.s
class MCUFlashImage:
    """A single image to write, consisting of an absolute address and a file.

    Args:
        addr (str): absolute flash address, e.g. '0x10000000'
        image (str): key into the environment ``images`` section, or a path
    """

    addr = attr.ib(validator=attr.validators.instance_of(str))
    image = attr.ib(validator=attr.validators.instance_of(str))


def _parse_images(value):
    """Normalize the ``images`` argument into a list of MCUFlashImage."""

    if value is None:
        return []

    if isinstance(value, dict):
        # mapping of addr -> image
        return [MCUFlashImage(addr=str(addr), image=str(image))
                for addr, image in value.items()]

    images = []
    for entry in value:
        if isinstance(entry, MCUFlashImage):
            images.append(entry)
        elif isinstance(entry, dict):
            images.append(MCUFlashImage(addr=str(entry["addr"]), image=str(entry["image"])))
        elif isinstance(entry, (list, tuple)):
            addr, image = entry
            images.append(MCUFlashImage(addr=str(addr), image=str(image)))
        else:
            raise ValueError(f"can not interpret MCU flash image entry: {entry!r}")
    return images


@attr.s(eq=False)
class MCUProbeDriver(Driver, ResetProtocol):
    """Common behaviour for probe based MCU flash drivers."""

    bindings = {
        "interface": {
            "USBDebugger", "NetworkUSBDebugger",
        },
    }

    device = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )
    images = attr.ib(default=None, converter=_parse_images)
    probe_serial = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )

    # name of the tool looked up in the environment ``tools`` section
    tool_key = None
    tool_default = None

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.logger = logging.getLogger(f"{self}:{self.target}")

        # When the driver is created without an environment (for example by
        # 'labgrid-client mcu-flash' without -c/LG_ENV), fall back to the board
        # config of this place, so that device/images/tools do not have to be
        # repeated on the command line.
        self._config = self.target.env.config if self.target.env else find_board_config(self.target.name)

        if self._config:
            self.tool = self._config.get_tool(self.tool_key)
        else:
            self.tool = self.tool_default

        self._apply_config_defaults()

    def _apply_config_defaults(self):
        """Fill unset attributes from this driver's section of the board config.

        Only values which were not passed explicitly are taken from the config,
        so an explicit argument always wins.
        """

        if not self._config:
            return

        try:
            targets = self._config.get_targets()
        except Exception:  # pylint: disable=broad-except
            return

        cls_name = type(self).__name__
        args = None
        for target_config in targets.values():
            drivers = target_config.get("drivers") or {}
            if isinstance(drivers, dict):
                candidate = drivers.get(cls_name)
            else:
                # drivers may be a list of single-key mappings
                candidate = None
                for entry in drivers:
                    if isinstance(entry, dict) and cls_name in entry:
                        candidate = entry[cls_name]
                        break
            if candidate is not None:
                args = candidate or {}
                break

        if args is None:
            return

        for key, value in args.items():
            if key in ("name", "bindings"):
                continue
            if not hasattr(self, key):
                continue
            # do not overwrite something the caller set explicitly
            current = getattr(self, key)
            if current not in (None, [], ""):
                continue
            if key == "images":
                value = _parse_images(value)
            self.logger.debug("using %s=%r from board config", key, value)
            setattr(self, key, value)

    def on_activate(self):
        pass

    def on_deactivate(self):
        pass

    def _resolve(self, image):
        """Resolve an image key or path and make it available to the exporter.

        A local file is copied to the exporter as usual. When the client does
        not have the file, the same path is looked for on the exporter itself,
        which is the common case when running the client from another host and
        the images already live on the exporter (e.g. in /tftpboot).
        """

        filename = image
        if self._config:
            try:
                filename = self._config.get_image_path(image)
            except KeyError:
                # not an images:: key, treat the value as a plain path
                filename = image

        if os.path.isfile(filename):
            mf = ManagedFile(filename, self.interface)
            mf.sync_to_resource()
            return mf.get_remote_path()

        # not on the client, so fall back to the exporter's own filesystem
        if self._exists_on_exporter(filename):
            self.logger.info(
                "%s is not on this host but exists on %s, using it directly",
                filename, self.interface.host,
            )
            return filename

        where = "this host"
        if isinstance(self.interface, NetworkResource):
            where = f"this host or on the exporter {self.interface.host}"
        raise ExecutionError(
            f"image '{filename}' was not found on {where}. Pass a path that exists "
            "on either side, or add it to the 'images' section of the board config"
        )

    def _exists_on_exporter(self, filename):
        """Return True if the exporter has a readable file at this path."""

        if not isinstance(self.interface, NetworkResource):
            # the exporter is this host, and the file is already known to be missing
            return False

        try:
            conn = sshmanager.open(self.interface.host)
            _, _, exitcode = conn.run(f"test -r {shlex.quote(filename)}")
        except Exception as e:  # pylint: disable=broad-except
            self.logger.debug("could not check %s on %s: %s", filename, self.interface.host, e)
            return False

        return exitcode == 0

    def _get_probe_serial(self):
        """Return the USB serial of the probe to use, or None.

        An explicit ``probe_serial`` on the driver wins. Otherwise the serial is
        taken from the bound USBDebugger/NetworkUSBDebugger resource, so that the
        right probe is picked automatically when several MCU-Link or J-Link
        probes are attached to the same host.
        """

        if self.probe_serial:
            return self.probe_serial

        return getattr(self.interface, "usb_serial", None)

    def _check_device(self):
        """Make sure a device name is configured.

        Without it the tool would be invoked as 'flash None', which fails in a
        confusing way.
        """

        if not self.device:
            raise ExecutionError(
                f"no device configured for {type(self).__name__}. Set 'device' on the "
                "driver in the environment config, e.g. device: 'MCXN947' for "
                "MR-MCXN-T1, 'MIMXRT1064xxxxA:EVK-MIMXRT1064' for MR-VMU-Tropic or "
                "'mimx95_cm7_mx25um' for the MR-NavQ95 Cortex-M"
            )

    def _run(self, args):
        if any(a is None for a in args):
            raise ExecutionError(f"incomplete command for {self.tool}: {args}")

        cmd = self.interface.command_prefix + [self.tool] + args
        self.logger.debug("running command '%s'", " ".join(cmd))
        output = processwrapper.check_output(cmd, print_on_silent_log=True)
        self._check_output(args, output)

    def _check_output(self, args, output):
        """Fail if the tool only printed its usage.

        A malformed command line makes these tools print their usage and still
        exit successfully, so nothing is written while the run still looks
        fine. Treat that as an error instead of reporting a flash that
        never happened.
        """

        if output is None:
            return

        if isinstance(output, bytes):
            output = output.decode(errors="replace")

        if "Usage:" in output and "Error" not in output:
            raise ExecutionError(
                f"{self.tool} printed its usage instead of running the command, so "
                "nothing was written. This means the command line was rejected:\n  "
                + " ".join(args)
            )

    def _load_args(self, addr, filename):
        raise NotImplementedError

    def _reset_args(self):
        raise NotImplementedError

    @Driver.check_active
    @step(args=["images"])
    def flash(self, images=None):
        """Write all configured images in order.

        Args:
            images: optional override, same format as the ``images`` attribute
        """

        images = _parse_images(images) if images is not None else self.images
        if not images:
            raise ExecutionError("no images configured for flashing")

        for entry in images:
            remote_path = self._resolve(entry.image)
            self.logger.info("writing %s to %s", remote_path, entry.addr)
            self._run(self._load_args(entry.addr, remote_path))

    @Driver.check_active
    @step(args=["filename", "addr"])
    def load(self, filename, addr):
        """Write a single file to an absolute address."""

        self._run(self._load_args(addr, self._resolve(filename)))

    @Driver.check_active
    @step()
    def reset(self):
        """Reset the target over the debug probe.

        These boards have no switchable power supply, so this stands in for a
        power cycle.
        """

        self._run(self._reset_args())


@target_factory.reg_driver
@attr.s(eq=False)
class LinkServerDriver(MCUProbeDriver):
    """Flash, erase and reset an MCU using NXP LinkServer over MCU-Link.

    This is the tool used by the NXP Robotics SDK for MR-MCXN-T1 (MCXN947) and
    MR-VMU-Tropic (i.MX RT1064).

    When several probes are attached to the same host, the probe is selected
    with ``--probe``, which has to appear before the device name because
    LinkServer's usage is ``flash [OPTIONS] DEVICE COMMAND``. LinkServer accepts
    either a probe serial number or, written as ``#N``, a probe index there.
    By default the serial of the bound USBDebugger resource is used, so the
    correct probe is picked automatically. ``probe_serial`` overrides it, and
    ``probe_index`` selects by index instead (which is not stable across
    reboots, so prefer the serial).

    Args:
        device (str): LinkServer device name, e.g. 'MCXN947' or
            'MIMXRT1064xxxxA:EVK-MIMXRT1064'
        images (list): images to write, each with an ``addr`` and an ``image``
        probe_serial (str): probe serial number, defaults to the serial of the
            bound USBDebugger resource
        probe_index (int): probe index, an alternative to the serial
    """

    tool_key = "linkserver"
    tool_default = "LinkServer"

    probe_index = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(int)),
    )

    def _common_args(self):
        self._check_device()

        args = ["flash"]
        if self.probe_index is not None:
            args += ["--probe", f"#{self.probe_index}"]
        else:
            serial = self._get_probe_serial()
            if serial:
                args += ["--probe", serial]
        args.append(self.device)
        return args

    def _load_args(self, addr, filename):
        return self._common_args() + ["load", "--addr", str(addr), filename]

    def _reset_args(self):
        return self._common_args() + ["reset"]

    @Driver.check_active
    @step()
    def erase(self):
        """Erase the whole flash, for a clean re-flash or recovery."""

        self._run(self._common_args() + ["erase"])


@target_factory.reg_driver
@attr.s(eq=False)
class PyOCDFlashDriver(MCUProbeDriver):
    """Flash and reset a target using pyOCD over a CMSIS-DAP or J-Link probe.

    This is the tool used by the NXP Robotics SDK to write the MR-NavQ95
    Cortex-M (M7) RTOS firmware into NOR flash, e.g.::

        pyocd flash -t mimx95_cm7_mx25um --base-address 0x28020000 \\
            nxp_imx95_default.mcuboot.bin -f 10m

    The i.MX95 targets are not in mainline pyOCD and need the NXP-Robotics
    fork. Since writing to NOR is not fully stable, ``retries`` allows
    repeating the command, as the documentation recommends.

    When several probes are attached to the same host, pyOCD selects one with
    ``-u``/``--uid``, which takes the probe's unique ID (its USB serial for
    CMSIS-DAP and J-Link probes). By default the serial of the bound
    USBDebugger resource is used, so the correct probe is picked automatically.
    ``probe_uid`` (or ``probe_serial``) overrides it.

    Args:
        device (str): pyOCD target name, e.g. 'mimx95_cm7_mx25um'
        images (list): images to write, each with an ``addr`` and an ``image``
        frequency (str): probe clock, e.g. '10m'; lower it (e.g. '4m') if
            flashing fails repeatedly
        retries (int): how many additional attempts to make per image
        probe_uid (str): unique ID of the probe, defaults to the serial of the
            bound USBDebugger resource
    """

    tool_key = "pyocd"
    tool_default = "pyocd"

    frequency = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )
    retries = attr.ib(default=0, validator=attr.validators.instance_of(int))
    probe_uid = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )

    def _get_probe_serial(self):
        # pyocd calls this the probe uid, keep it as an alias
        if self.probe_uid:
            return self.probe_uid

        return super()._get_probe_serial()

    def _target_args(self):
        self._check_device()
        args = ["-t", self.device]
        uid = self._get_probe_serial()
        if uid:
            args += ["-u", uid]
        return args

    def _load_args(self, addr, filename):
        args = ["flash"] + self._target_args()
        args += ["--base-address", str(addr), filename]
        if self.frequency:
            args += ["-f", self.frequency]
        return args

    def _reset_args(self):
        return ["reset"] + self._target_args()

    def _run_with_retries(self, args):
        attempts = self.retries + 1
        for attempt in range(1, attempts + 1):
            try:
                self._run(args)
                return
            except Exception:  # pylint: disable=broad-except
                if attempt == attempts:
                    raise
                self.logger.warning(
                    "pyocd command failed (attempt %d/%d), retrying",
                    attempt, attempts,
                )

    @Driver.check_active
    @step(args=["images"])
    def flash(self, images=None):
        images = _parse_images(images) if images is not None else self.images
        if not images:
            raise ExecutionError("no images configured for flashing")

        for entry in images:
            remote_path = self._resolve(entry.image)
            self.logger.info("writing %s to %s", remote_path, entry.addr)
            self._run_with_retries(self._load_args(entry.addr, remote_path))

    @Driver.check_active
    @step(args=["filename", "addr"])
    def load(self, filename, addr):
        self._run_with_retries(self._load_args(addr, self._resolve(filename)))

    @Driver.check_active
    @step()
    def erase(self):
        """Erase the whole flash of the target."""

        self._run(["erase"] + self._target_args() + ["--chip"])
