import attr

from ..factory import target_factory
from ..protocol import BootstrapProtocol
from ..step import step
from ..util.managedfile import ManagedFile
from .common import Driver

from ..util.helper import processwrapper


@target_factory.reg_driver
@attr.s(eq=False)
class FlashScriptDriver(Driver, BootstrapProtocol):
    bindings = {
        "device": {
            "USBFlashableDevice",
            "NetworkUSBFlashableDevice",
        },
    }
    priorities = {BootstrapProtocol: -10}
    script = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str)),
    )
    args = attr.ib(
        default=attr.Factory(list),
        validator=attr.validators.optional(attr.validators.instance_of(list)),
    )
    wait = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of((int, float))),
    )

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        if self.wait is not None:
            self.device.timeout = float(self.wait)

    def on_activate(self):
        pass

    def on_deactivate(self):
        pass

    @Driver.check_active
    @step(args=["script"])
    def flash(self, script=None, args=None, timeout=None, image=None):
        """
        Transfers and remotely executes the script

        Args:
            script (str): optional, path to the script to write to bound Flashable Device,
                a path starting with ':' is a script on the host providing the device,
                which is executed there without transferring it
            args (list of str): optional, arguments for the script, overriding the configured ones
            timeout (int): optional, timeout for the script in seconds
            image (str): optional, path on the host providing the device, available as {image}
        """
        if script is None and self.script is not None:
            script = self.script
            if not script.startswith(":"):
                script = self.target.env.config.get_image_path(script)
        assert script, "flash requires a script"

        if args is None:
            args = self.args

        keys = {"device": self.device}
        if script.startswith(":"):
            path = script[1:]
        else:
            mf = ManagedFile(script, self.device)
            mf.sync_to_resource()
            keys["file"] = mf
            path = mf.get_remote_path()
        if image is not None:
            keys["image"] = image
        cmd = [path] + [a.format(**keys) for a in args]

        self.logger.debug("Running command '%s'", " ".join(cmd))
        processwrapper.check_wrapped_output(
            self.device, cmd, print_on_silent_log=True, timeout=timeout
        )

    @Driver.check_active
    @step(args=["filename"])
    def load(self, filename):
        """
        Runs the configured script with filename available as {image}

        Args:
            filename (str): path on the host providing the device, it is not transferred
        """
        self.flash(image=filename)
