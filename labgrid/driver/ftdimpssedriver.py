import attr

from ..factory import target_factory
from ..resource.remote import NetworkFTDIMPSSE
from ..util.agentwrapper import AgentWrapper
from .common import Driver

SUPPORTED_FTDIS = [
    "2232",
    "2232h",
    "4232h",
]
FTDI_INTERFACE_JTAG = 1
FTDI_INTERFACE_I2C = 2


@target_factory.reg_driver
@attr.s(eq=False)
class FTDIMPSSEDriver(Driver):
    """
    FTDIMPSSEDriver - Driver to access an FTDI interface in MPSSE mode using
    pyftdi utilities (EEPROM dump, i2cdetect, i2ctransfer).

    The pyftdi dependency is kept on the exporter side: all operations are
    executed by the 'ftdimpsse' agent.

    The mask and val attributes control the FTDI GPIO context lines used to
    drive the I2C bus (e.g. a bus mux). They default to the wiring of the
    MPSSE-capable chips supported by the profiles and can be overridden to
    match a specific board.
    """

    bindings = {"port": {"FTDIMPSSE", NetworkFTDIMPSSE}}

    PROFILES = {
        "2232": {
            "url_base": "ftdi://ftdi:2232",
            "mask": (1 << 13) | (1 << 14),
            "val": 1 << 13,
        },
        "2232h": {
            "url_base": "ftdi://ftdi:2232h",
            "mask": (1 << 13) | (1 << 14),
            "val": 1 << 13,
        },
        "4232h": {
            "url_base": "ftdi://ftdi:4232h",
            "mask": 1 << 5,
            "val": 1 << 5,
        },
    }

    ftdichip = attr.ib(default="2232h", validator=attr.validators.in_(SUPPORTED_FTDIS))
    mask = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(int)))
    val = attr.ib(default=None, validator=attr.validators.optional(attr.validators.instance_of(int)))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.wrapper = None
        self.proxy = None

    def on_activate(self):
        host = self.port.host if isinstance(self.port, NetworkFTDIMPSSE) else None
        self.wrapper = AgentWrapper(host)
        self.proxy = self.wrapper.load("ftdimpsse")

    def on_deactivate(self):
        if self.wrapper:
            self.wrapper.close()
        self.wrapper = None
        self.proxy = None

    def _get_cfg(self):
        return self.PROFILES[self.ftdichip]

    def _get_url(self, interface_index):
        base = self._get_cfg()["url_base"]
        serial = getattr(self.port, "serial", None)
        if serial:
            return f"{base}:{serial}/{interface_index}"

        return f"{base}/{interface_index}"

    def _get_jtag_url(self):
        return self._get_url(FTDI_INTERFACE_JTAG)

    def _get_i2c_url(self):
        return self._get_url(FTDI_INTERFACE_I2C)

    def _get_mask(self):
        return self._get_cfg()["mask"] if self.mask is None else self.mask

    def _get_val(self):
        return self._get_cfg()["val"] if self.val is None else self.val

    @Driver.check_active
    def dump_eeprom(self):
        return self.proxy.dump_eeprom(self._get_jtag_url())

    @Driver.check_active
    def i2cdetect(self):
        return self.proxy.i2cdetect(self._get_i2c_url(), self._get_mask(), self._get_val())

    @Driver.check_active
    def i2ctransfer(self, args):
        return self.proxy.i2ctransfer(self._get_i2c_url(), self._get_mask(), self._get_val(), args)
