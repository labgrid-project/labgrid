import json
import os
import re
import subprocess

import attr

from ..factory import target_factory
from ..protocol import BootstrapProtocol
from ..step import step
from ..util.helper import processwrapper
from ..util.managedfile import ManagedFile
from .common import Driver
from .exception import ExecutionError

_IN_DIR = 'cd "$1" && shift && exec "$@"'
# SETOOLS writes into its subdirectories, except the firmware store alif/, and
# into isp_config_data.cfg, which the driver writes itself. So only those
# subdirectories are copied, everything else is linked.
_PREPARE = """[ -d "$1" ] || { echo "$1: no such directory"; exit 1; }
for f in "$1"/*; do
  case ${f##*/} in
    isp_config_data.cfg) ;;
    alif) ln -s "$f" "$2" ;;
    *) if [ -d "$f" ]; then cp -a "$f" "$2"; else ln -s "$f" "$2"; fi ;;
  esac
done"""
_WRITE_FILE = 'cat > "$1"'
_ISP_CONFIG = (
    "comport {port}\ntimeout tx 2.0\ntimeout rx 2.0\nstopbits 1\nbytesize 8\nrtscts   False\nxonxoff  False\n"
)


@target_factory.reg_driver
@attr.s(eq=False)
class AlifSEToolsDriver(Driver, BootstrapProtocol):
    """Writes an ATOC image set to the MRAM of an Alif SoC over its Secure
    Enclave UART, using the Alif Security Toolkit (SETOOLS) installed on the
    host providing the UART."""

    bindings = {
        "port": {
            "USBFlashableDevice",
            "NetworkUSBFlashableDevice",
        },
    }
    image = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )
    setools = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )
    timeout = attr.ib(default=1200, validator=attr.validators.instance_of((int, float)))
    wait = attr.ib(default=10.0, validator=attr.validators.instance_of((int, float)))
    gen_toc_args = attr.ib(default=attr.Factory(list), validator=attr.validators.instance_of(list))
    write_args = attr.ib(default=attr.Factory(list), validator=attr.validators.instance_of(list))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.port.timeout = float(self.wait)
        if self.setools is None:
            if self.target.env:
                self.setools = self.target.env.config.get_tool("alif-setools")
            else:
                self.setools = "alif-setools"

    @staticmethod
    def _image_set(path):
        if os.path.isdir(path):
            directory, atoc = path, os.path.join(path, "atoc.json")
        else:
            directory, atoc = os.path.dirname(path), path
        if not os.path.isfile(atoc):
            raise ValueError(f"{atoc} not found")

        files = []
        for name in sorted(os.listdir(directory)):
            full = os.path.join(directory, name)
            if not os.path.isfile(full):
                raise ValueError(f"{full}: only files are supported in the image directory")
            files.append(full)

        with open(atoc) as f:
            config = json.load(f)

        stock, part = [], ""
        for entry in config.values():
            binary = entry.get("binary") if isinstance(entry, dict) else None
            if not binary:
                continue
            if binary != os.path.basename(binary):
                raise ValueError(f"{atoc}: binary {binary!r} must be a plain file name")
            full = os.path.join(directory, binary)
            if not os.path.isfile(full):
                stock.append(binary)
            elif binary.endswith(".json"):
                with open(full) as f:
                    part = json.load(f).get("metadata", {}).get("device", part)
        return atoc, files, stock, part

    def _run(self, cmd, cwd=None, **kwargs):
        if cwd is not None:
            cmd = ["sh", "-c", _IN_DIR, "sh", cwd, *cmd]
        out = processwrapper.check_wrapped_output(self.port, cmd, timeout=float(self.timeout), **kwargs)
        return out.decode(errors="replace")

    def _probe(self, work):
        # tools-config -a stores the detected part in utils/global-cfg.db, which
        # app-gen-toc and app-write-mram use. It ends in its options menu, where
        # 5 is Exit. It returns 0 also when the board does not answer.
        try:
            out = self._run(["./tools-config", "-a"], cwd=work, input=b"5\n")
        except subprocess.CalledProcessError as e:
            out = e.output.decode(errors="replace")
        if "[INFO] Device connected" not in out:
            raise ExecutionError(f"no answer from the Secure Enclave on {self.port.devnode}", stdout=out.splitlines())

        config = json.loads(self._run(["cat", "utils/global-cfg.db"], cwd=work))
        match = re.search(r"\((\w+)\)", config["DEVICE"]["Part#"])
        return match[1] if match else ""

    @Driver.check_active
    @step(args=["filename"])
    def load(self, filename=None):
        """Writes an image set to the MRAM.

        Args:
            filename (str): image directory with an atoc.json, or the ATOC
                config itself. All files of its directory are transferred;
                files the ATOC config references but the directory lacks are
                taken from SETOOLS, which ships stubs and default configs.
        """
        if filename is None and self.image is not None and self.target.env:
            filename = self.target.env.config.get_image_path(self.image)
        if filename is None:
            raise ValueError("No image given: pass a filename to load() or set the image attribute")

        atoc, files, stock, part = self._image_set(os.path.abspath(filename))
        remote = []
        for path in files:
            mf = ManagedFile(path, self.port)
            mf.sync_to_resource()
            remote.append((os.path.basename(path), mf.get_remote_path()))

        work = self._run(["mktemp", "-d"]).strip()
        try:
            self._run(["sh", "-c", _PREPARE, "sh", self.setools, work])
            self._run(
                ["sh", "-c", _WRITE_FILE, "sh", f"{work}/isp_config_data.cfg"],
                input=_ISP_CONFIG.format(port=self.port.devnode).encode(),
            )

            board = self._probe(work)
            self.logger.info("found %s on %s", board, self.port.devnode)
            if part and part != board:
                raise ExecutionError(f"board is {board}, images are for {part}")

            available = set(self._run(["ls", "-1", "build/images", "build/config"], cwd=work).splitlines())
            missing = [name for name in stock if name not in available]
            if missing:
                raise ExecutionError(f"neither in the image directory nor in SETOOLS: {', '.join(missing)}")
            for name in stock:
                self.logger.warning("%s is not in the image directory, using the one from SETOOLS", name)

            for name, path in remote:
                subdir = "config" if name.endswith(".json") else "images"
                self._run(["cp", "--", path, f"{work}/build/{subdir}/{name}"])

            atoc_name = os.path.basename(atoc)
            self._run(
                ["./app-gen-toc", "-f", f"build/config/{atoc_name}", *self.gen_toc_args],
                cwd=work,
                stdin=subprocess.DEVNULL,
                print_on_silent_log=True,
            )
            self._run(
                ["./app-write-mram", "-c", self.port.devnode, "-p", *self.write_args],
                cwd=work,
                stdin=subprocess.DEVNULL,
                print_on_silent_log=True,
            )
        finally:
            self._run(["rm", "-rf", work])
