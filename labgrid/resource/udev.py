import queue
import warnings
from collections import OrderedDict
from importlib import import_module

import attr

from ..factory import target_factory
from .common import ManagedResource, ResourceManager
from .base import SerialPort, NetworkInterface
from ..util import Timeout


@attr.s(eq=False)
class UdevManager(ResourceManager):
    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        self.queue = queue.Queue()
        self._devices = {}

        self._pyudev = import_module('pyudev')
        self._context = self._pyudev.Context()
        self._monitor = self._pyudev.Monitor.from_netlink(self._context)
        self._observer = self._pyudev.MonitorObserver(self._monitor,
                                                callback=self._insert_into_queue)
        self._observer.start()

    def on_resource_added(self, resource):
        subsystem = resource.match['SUBSYSTEM']
        if subsystem not in self._devices:
            self._devices[subsystem] = [(device, {}) for device in self._context.list_devices(subsystem=subsystem)]
        for device, cache in self._devices[subsystem]:
            if resource.try_match(device, cache):
                self.logger.debug(" matched successfully against %s", resource.device)

    def _insert_into_queue(self, device):
        self.queue.put(device)

    def poll(self):
        timeout = Timeout(0.1)
        while not timeout.expired:
            try:
                device = self.queue.get(False)
            except queue.Empty:
                break
            self._devices.clear()
            self.logger.debug("%s: %s", device.action, device)
            cache = {}
            for resource in self.resources:
                if resource.try_match(device, cache):
                    self.logger.debug(" matched successfully")

@attr.s(eq=False)
class USBResource(ManagedResource):
    manager_cls = UdevManager

    match = attr.ib(factory=dict, validator=attr.validators.instance_of(dict), hash=False)
    device = attr.ib(default=None, hash=False)
    suggest = attr.ib(default=False, hash=False, repr=False)

    def __attrs_post_init__(self):
        self.timeout = 5.0
        self.match.setdefault('SUBSYSTEM', 'usb')
        super().__attrs_post_init__()

    def filter_match(self, device):  # pylint: disable=unused-argument
        return True

    def suggest_match(self, device):
        meta = OrderedDict()
        suggestions = []

        if self.device.device_node:
            meta['device node'] = self.device.device_node
        if list(self.device.tags):
            meta['udev tags'] = ', '.join(self.device.tags)
        if self.device.properties.get('ID_VENDOR'):
            meta['vendor'] = self.device.properties.get('ID_VENDOR')
        if self.device.properties.get('ID_VENDOR_FROM_DATABASE'):
            meta['vendor (DB)'] = self.device.properties.get('ID_VENDOR_FROM_DATABASE')
        if self.device.properties.get('ID_MODEL'):
            meta['model'] = self.device.properties.get('ID_MODEL')
        if self.device.properties.get('ID_MODEL_FROM_DATABASE'):
            meta['model (DB)'] = self.device.properties.get('ID_MODEL_FROM_DATABASE')
        if self.device.properties.get('ID_REVISION'):
            meta['revision'] = self.device.properties.get('ID_REVISION')

        path = self.device.properties.get('ID_PATH')
        if path:
            suggestions.append({'ID_PATH': path})
        elif self.match.get('@SUBSYSTEM', None) == 'usb':
            path = self._get_usb_device().properties.get('ID_PATH')
            if path:
                suggestions.append({'@ID_PATH': path})

        serial = self.device.properties.get('ID_SERIAL_SHORT')
        interface_num = self.device.properties.get('ID_USB_INTERFACE_NUM')
        if serial:
            if interface_num is not None:
                suggestions.append({'ID_SERIAL_SHORT': serial,
                                    'ID_USB_INTERFACE_NUM': interface_num})
            else:
                suggestions.append({'ID_SERIAL_SHORT': serial})
        elif self.match.get('@SUBSYSTEM', None) == 'usb':
            serial = self._get_usb_device().properties.get('ID_SERIAL_SHORT')
            interface_num = self._get_usb_device().properties.get('ID_USB_INTERFACE_NUM')
            if serial:
                if interface_num is not None:
                    suggestions.append({'@ID_SERIAL_SHORT': serial,
                                        '@ID_USB_INTERFACE_NUM': interface_num})
                else:
                    suggestions.append({'@ID_SERIAL_SHORT': serial})

        # Multi-port USB serial adapters (e.g. WCH CH34x, FTDI multi) expose
        # several ports under one USB interface, so ID_PATH / ID_SERIAL_SHORT /
        # ID_USB_INTERFACE_NUM are identical for every port and the suggestions
        # above are ambiguous. The kernel's per-port `port_number` sysfs attr on
        # an ancestor is stable across re-enumeration; fold it into each
        # suggestion (as an `@` ancestor match) so every port is unique.
        for ancestor in self.device.ancestors:
            if ancestor.attributes.get('port_number') is not None:
                port_number = ancestor.attributes.asstring('port_number')
                for suggestion in suggestions:
                    suggestion['@port_number'] = port_number
                meta['port_number'] = port_number
                break

        return meta, suggestions

    def try_match(self, device, cache):
        if self.device is None:  # new device
            def values(dev, key):
                return (
                    dev.properties.get(key),
                    dev.attributes.asstring(key) if dev.attributes.get(key) else None,
                    getattr(dev, key, None),
                )

            def match_single(key, value):
                if key not in cache:
                    cache[key] = values(device, key)
                return value in cache[key]

            def match_ancestors(key, value):
                if key not in cache:
                    cache[key] = tuple(v for ancestor in device.ancestors for v in values(ancestor, key[1:]))
                return value in cache[key]

            # process matches, SUBSYSTEM first
            for k, v in sorted(self.match.items(), key=lambda item: item[0] != 'SUBSYSTEM'):
                if k.startswith('@'):
                    if not match_ancestors(k, v):
                        return False
                else:
                    if not match_single(k, v):
                        return False

            if not self.filter_match(device):
                return False
        else:  # update
            if self.device.sys_path != device.sys_path:
                return False

        self.logger.debug(" found match: %s", self)

        if self.suggest and device.action in [None, 'add']:
            self.device = device
            self.suggest(self, *self.suggest_match(device))
            self.device = None
            return False

        if device.action in [None, 'add']:
            if self.avail:
                warnings.warn(f"udev device {device} is already available")
            self.device = device
        elif device.action in ['change', 'move']:
            self.device = device
        elif device.action in ['unbind', 'remove']:
            self.device = None

        self.avail = self.device is not None
        self.update()

        return True

    def update(self):
        pass

    @property
    def busnum(self):
        device = self._get_usb_device()
        if device:
            return int(device.properties.get('BUSNUM'))

        return None

    @property
    def devnum(self):
        device = self._get_usb_device()
        if device:
            return int(device.properties.get('DEVNUM'))

        return None

    def _get_usb_device(self):
        device = self.device
        if self.device is not None and (self.device.subsystem != 'usb'
                                        or self.device.device_type != 'usb_device'):
            device = self.device.find_parent('usb', 'usb_device')
        return device

    @property
    def path(self):
        device = self._get_usb_device()
        if device:
            return str(device.sys_name)

        return None

    @property
    def vendor_id(self):
        device = self._get_usb_device()
        if device:
            return int(device.properties.get('ID_VENDOR_ID'), 16)

        return None

    @property
    def model_id(self):
        device = self._get_usb_device()
        if device:
            return int(device.properties.get('ID_MODEL_ID'), 16)

        return None

    def read_attr(self, attribute):
        """read uncached attribute value"""
        if self.device is not None:
            self.device.attributes.unset(attribute)
            return self.device.attributes.get(attribute)

        return None


@target_factory.reg_resource
@attr.s(eq=False)
class USBSerialPort(USBResource, SerialPort):
    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'tty'
        self.match['@SUBSYSTEM'] = 'usb'
        if self.port:
            warnings.warn(
                "USBSerialPort: The port attribute will be overwritten by udev.\n"
                "Please use udev matching as described in http://labgrid.readthedocs.io/en/latest/configuration.html#udev-matching"  # pylint: disable=line-too-long
            )
        super().__attrs_post_init__()

    def update(self):
        super().update()
        if self.device is not None:
            self.port = self.device.device_node
        else:
            self.port = None

@target_factory.reg_resource
@attr.s(eq=False)
class USBMassStorage(USBResource):
    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'block'
        self.match['DEVTYPE'] = 'disk'
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

    # Overwrite the avail attribute with our internal property
    @property
    def avail(self):
        return self.path is not None

    # Forbid the USBResource super class to set the avail property
    @avail.setter
    def avail(self, prop):
        pass

    @property
    def path(self):
        if self.device is not None:
            return self.device.device_node

        return None

@target_factory.reg_resource
@attr.s(eq=False)
class IMXUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        # Extracted from `uuu -udev` command (v. 1.5.243)
        if match not in [
            # SDPS: entries
            ("1fc9", "012f"),  # MX8QXP
            ("1fc9", "0129"),  # MX8QM
            ("1fc9", "0147"),  # MX8DXL
            ("15a2", "004f"),  # MX28
            ("1fc9", "013e"),  # MX815
            ("1fc9", "0146"),  # MX865
            ("1fc9", "014a"),  # MX8ULP
            ("1fc9", "014b"),  # MX8ULP
            ("1fc9", "014e"),  # MX93
            ("1fc9", "0159"),  # MX91
            ("1fc9", "015d"),  # MX95
            ("1fc9", "015c"),  # MX95
            ("1fc9", "0027"),  # MX943
            ("1fc9", "0028"),  # MX952/MX937
            # SDP: entries
            ("066f", "3780"),  # MX23
            ("15a2", "0030"),  # MX35
            ("15a2", "0041"),  # MX51
            ("15a2", "004e"),  # MX53
            ("15a2", "0052"),  # MX50
            ("15a2", "0076"),  # MX7D
            ("15a2", "0054"),  # MX6Q
            ("15a2", "0061"),  # MX6D
            ("15a2", "0063"),  # MX6SL
            ("15a2", "0071"),  # MX6SX
            ("15a2", "007d"),  # MX6UL
            ("15a2", "0080"),  # MX6ULL
            ("1fc9", "0128"),  # MX6SLL
            ("1fc9", "0126"),  # MX7ULP
            ("1fc9", "0135"),  # MXRT106X
            ("1fc9", "0134"),  # MX8MM
            ("1fc9", "012b"),  # MX8MQ
            # SDPU:/SDPV: entries
            ("0525", "b4a4"),  # SPL/SPL1
            ("1fc9", "0151"),  # SPL1
            ("3016", "1001"),  # SPL/SPL1
            # FBK: entries
            ("066f", "9afe"),  # FBK
            ("066f", "9bff"),  # FBK
            ("1fc9", "0153"),  # FBK
            # FB: entries
            ("0525", "a4a5"),  # FB
            ("18d1", "0d02"),  # FB
            ("3016", "0001"),  # FB
            ("1fc9", "0152"),  # FB
            ("0483", "0afb"),  # FB
            # Existing in previous code and not in UUU list, for legacy compatibility
            ("15a2", "003a"),
            ("1b67", "4fff"),
        ]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class RKUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("2207", "110a"),  # RV1108
                         ("2207", "110b"),  # RV1126
                         ("2207", "110c"),  # RV1106
                         ("2207", "110e"),  # RV1103B
                         ("2207", "110f"),  # RV1126B
                         ("2207", "300a"),  # RK3066
                         ("2207", "301a"),  # RK3036
                         ("2207", "310b"),  # RK3188
                         ("2207", "310c"),  # RK3128
                         ("2207", "320a"),  # RK3288
                         ("2207", "320b"),  # RK322X
                         ("2207", "320c"),  # RK3328
                         ("2207", "330a"),  # RK3368
                         ("2207", "330c"),  # RK3399
                         ("2207", "330d"),  # PX30
                         ("2207", "330e"),  # RK3308
                         ("2207", "350a"),  # RK3568
                         ("2207", "350b"),  # RK3588
                         ("2207", "350c"),  # RK3528
                         ("2207", "350d"),  # RK3562
                         ("2207", "350e"),  # RK3576
                         ("2207", "350f"),  # RK3506
                         ]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class MXSUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("066f", "3780"), ("15a2", "004f")]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class SamsungUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("04e8", "1234")]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class SunxiUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("1f3a", "efe8")]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class TegraUSBLoader(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("0955", "7340"), ("0955", "7140"),
                         ("0955", "7740")]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class AndroidUSBFastboot(USBResource):
    usb_vendor_id = attr.ib(default='1d6b', validator=attr.validators.instance_of(str))
    usb_product_id = attr.ib(default='0104', validator=attr.validators.instance_of(str))
    def filter_match(self, device):
        if device.properties.get("adb_user") == "yes":
            return True
        if device.properties.get('ID_VENDOR_ID') != self.usb_vendor_id:
            return False
        if device.properties.get('ID_MODEL_ID') != self.usb_product_id:
            return False
        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class AndroidFastboot(AndroidUSBFastboot):
    def __attrs_post_init__(self):
        warnings.warn("AndroidFastboot is deprecated, use AndroidUSBFastboot instead",
                      DeprecationWarning)
        super().__attrs_post_init__()

@target_factory.reg_resource
@attr.s(eq=False)
class DFUDevice(USBResource):
    def filter_match(self, device):
        if ':fe0102:' not in device.properties.get('ID_USB_INTERFACES', ''):
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class USBNetworkInterface(USBResource, NetworkInterface):
    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'net'
        self.match['@SUBSYSTEM'] = 'usb'
        if self.ifname:
            warnings.warn(
                "USBNetworkInterface: The ifname attribute will be overwritten by udev.\n"
                "Please use udev matching as described in http://labgrid.readthedocs.io/en/latest/configuration.html#udev-matching"  # pylint: disable=line-too-long
            )
        super().__attrs_post_init__()

    def update(self):
        super().update()
        if self.device is not None:
            self.ifname = self.device.properties.get('INTERFACE')
        else:
            self.ifname = None

    @property
    def if_state(self):
        value = self.read_attr('operstate')
        if value is not None:
            value = value.decode('ascii')
        return value

@target_factory.reg_resource
@attr.s(eq=False)
class AlteraUSBBlaster(USBResource):
    def filter_match(self, device):
        if device.properties.get('ID_VENDOR_ID') != "09fb":
            return False
        if device.properties.get('ID_MODEL_ID') not in ["6010", "6810"]:
            return False
        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class SFEmulator(USBResource):
    """The SFEmulator describes an attached Dediprog EM100-PRO SPI-flash
    emulator, identified via usb using udev.

    The EM100-PRO has no USB serial number, so it is normally matched by its
    USB path.

    Args:
        chip (str): SPI-flash chip to emulate, e.g. W25Q64CV
    """
    chip = attr.ib(
        default=None,
        validator=attr.validators.instance_of(str)
    )

    def filter_match(self, device):
        if device.properties.get('ID_VENDOR_ID') != "04b4":
            return False
        if device.properties.get('ID_MODEL_ID') != "1235":
            return False
        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class SigrokUSBDevice(USBResource):
    """The SigrokUSBDevice describes an attached sigrok device with driver and
    optional channel mapping, it is identified via usb using udev.

    This is used for devices which communicate over a custom USB protocol.

    Args:
        driver (str): driver to use with sigrok
        channels (str): a sigrok channel mapping as described in the sigrok-cli man page
        channel_group (str): a sigrok channel group as described in the sigrok-cli man page
    """
    driver = attr.ib(
        default=None,
        validator=attr.validators.instance_of(str)
    )
    channels = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str))
    )

    channel_group = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str))
    )

    def __attrs_post_init__(self):
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

@target_factory.reg_resource
@attr.s(eq=False)
class SigrokUSBSerialDevice(USBResource):
    """The SigrokUSBSerialDevice describes an attached sigrok device with driver and
    optional channel mapping, it is identified via usb using udev.

    This is used for devices which communicate over an emulated serial device.

    Args:
        driver (str): driver to use with sigrok
        channels (str): a sigrok channel mapping as described in the sigrok-cli man page
        channel_group (str): a sigrok channel group as described in the sigrok-cli man page
    """
    driver = attr.ib(
        default=None,
        validator=attr.validators.instance_of(str)
    )
    channels = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str))
    )
    channel_group = attr.ib(
        default=None,
        validator=attr.validators.optional(attr.validators.instance_of(str))
    )

    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'tty'
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

    @property
    def path(self):
        if self.device is not None:
            return self.device.device_node

        return None

@target_factory.reg_resource
@attr.s(eq=False)
class USBSDWireDevice(USBResource):
    """The USBSDWireDevice describes an attached SDWire device,
    it is identified via USB using udev
    """

    disk_path = attr.ib(
        default=None,
        validator=attr.validators.optional(str)
    )

    def __attrs_post_init__(self):
        self.control_serial = None
        self.match['ID_VENDOR_ID'] = '04e8'
        self.match['ID_MODEL_ID'] = '6001'
        self.match['@ID_VENDOR_ID'] = '0424'
        self.match['@ID_MODEL_ID'] = '2640'
        super().__attrs_post_init__()

    # Overwrite the avail attribute with our internal property
    @property
    def avail(self):
        return bool(self.disk_path and self.control_serial)

    # Forbid the USBResource super class to set the avail property
    @avail.setter
    def avail(self, prop):
        pass

    # Overwrite the poll function. Only mark the SDWire as available if both
    # control_serial and disk_path are available.
    def poll(self):
        super().poll()
        if self.device is not None and not self.avail:
            for child in self.device.parent.children:
                if child.subsystem == 'block' and child.device_type == 'disk':
                    self.disk_path = child.device_node
            self.control_serial = self.device.properties.get('ID_SERIAL_SHORT')

    def update(self):
        super().update()
        if self.device is None:
            self.disk_path = None
            self.control_serial = None

    @property
    def path(self):
        return self.disk_path

@target_factory.reg_resource
@attr.s(eq=False)
class USBSDWire3Device(USBResource):
    """The USBSDWire3Device describes an attached SDWire3 device,
    it is identified via USB using udev
    """

    control_serial = attr.ib(
        default=None,
        validator=attr.validators.optional(str)
    )
    disk_path = attr.ib(
        default=None,
        validator=attr.validators.optional(str)
    )

    def __attrs_post_init__(self):
        self.match['ID_VENDOR_ID'] = '0bda'
        self.match['ID_MODEL_ID'] = '0316'
        self.match['@ID_VENDOR_ID'] = '1d6b'
        self.match['@ID_MODEL_ID'] = '0002'
        super().__attrs_post_init__()

    # Overwrite the avail attribute with our internal property
    @property
    def avail(self):
        return bool(self.control_serial)

    # Forbid the USBResource super class to set the avail property
    @avail.setter
    def avail(self, prop):
        pass

    # Overwrite the poll function. Only mark the SDWire3 as available if both
    # paths are available.
    def poll(self):
        super().poll()
        if self.device is not None and not self.avail:
            for child in self.device.parent.children:
                if child.subsystem == 'block' and child.device_type == 'disk':
                    self.disk_path = child.device_node
            self.control_serial = self.device.properties.get('ID_SERIAL_SHORT')

    def update(self):
        super().update()
        if self.device is None:
            self.disk_path = None
            self.control_serial = None

    @property
    def path(self):
        return self.disk_path

@target_factory.reg_resource
@attr.s(eq=False)
class USBSDMuxDevice(USBResource):
    """The USBSDMuxDevice describes an attached USBSDMux device,
    it is identified via USB using udev
    """

    control_path = attr.ib(default=None)
    disk_path = attr.ib(default=None)

    def __attrs_post_init__(self):
        self.match['ID_VENDOR_ID'] = '0424'
        self.match['ID_MODEL_ID'] = '4041'
        super().__attrs_post_init__()

    # Overwrite the avail attribute with our internal property
    @property
    def avail(self):
        return bool(self.disk_path and self.control_path)

    # Forbid the USBResource super class to set the avail property
    @avail.setter
    def avail(self, prop):
        pass

    # Overwrite the poll function. Only mark the SDMux as available if both
    # paths are available.
    def poll(self):
        super().poll()
        if self.device is not None and not self.avail:
            for child in self.device.children:
                if child.subsystem == 'block' and child.device_type == 'disk':
                    self.disk_path = child.device_node
                elif child.subsystem == 'scsi_generic':
                    self.control_path = child.device_node

    def update(self):
        super().update()
        if self.device is None:
            self.control_path = None
            self.disk_path = None

    @property
    def path(self):
        return self.disk_path


@target_factory.reg_resource
@attr.s(eq=False)
class USBHub(USBResource):
    """The USBHub describes a USB hub.

    This is mainly useful to monitor if all expected hubs are detected.
    """
    def __attrs_post_init__(self):
        self.match['DEVTYPE'] = 'usb_interface'
        self.match['DRIVER'] = 'hub'
        super().__attrs_post_init__()


@target_factory.reg_resource
@attr.s(eq=False)
class USBPowerPort(USBResource):
    """The USBPowerPort describes a single port on an USB hub which supports
    power control.

    Args:
        index (int): index of the downstream port on the USB hub
    """
    index = attr.ib(default=None, validator=attr.validators.instance_of(int))
    def __attrs_post_init__(self):
        self.match['DEVTYPE'] = 'usb_interface'
        self.match['DRIVER'] = 'hub'
        super().__attrs_post_init__()

@target_factory.reg_resource
@attr.s(eq=False)
class SiSPMPowerPort(USBResource):
    """This resource describes a SiS-PM (Silver Shield PM) power port.

    Args:
        index (int): port index
    """
    index = attr.ib(default=None, validator=attr.validators.instance_of(int))

    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [
                ("04b4", "fd10"), ("04b4", "fd11"),
                ("04b4", "fd12"), ("04b4", "fd13"),
                ("04b4", "fd15")]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class USBVideo(USBResource):
    def filter_match(self, device):
        capabilities = device.properties.get('ID_V4L_CAPABILITIES').split(':')

        if 'capture' not in capabilities:
            return False

        return super().filter_match(device)

    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'video4linux'
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

    @property
    def path(self):
        if self.device is not None:
            return self.device.device_node

        return None

@target_factory.reg_resource
@attr.s(eq=False)
class USBAudioInput(USBResource):
    # the ALSA PCM device number (as in hw:CARD=<card>,DEV=<index>)
    index = attr.ib(default=0, validator=attr.validators.instance_of(int))

    def filter_match(self, device):
        suffix = f"D{self.index}c"

        if not device.sys_name.endswith(suffix):
            return False

        return super().filter_match(device)

    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'sound'
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

    @property
    def path(self):
        "the device node (for example /dev/snd/pcmC3D0c)"
        if self.device is not None:
            return self.device.device_node

        return None

    @property
    def alsa_name(self):
        "the ALSA device name (for example hw:CARD=3,DEV=0)"
        if self.device is not None:
            return f"hw:CARD={self.device.parent.attributes.asint('number')},DEV={self.index}"

        return None

@target_factory.reg_resource
@attr.s(eq=False)
class USBTMC(USBResource):
    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'usbmisc'
        self.match['@DRIVER'] = 'usbtmc'
        self.match['@SUBSYSTEM'] = 'usb'
        super().__attrs_post_init__()

    @property
    def path(self):
        if self.device is not None:
            return self.device.device_node

        return None

@target_factory.reg_resource
@attr.s(eq=False)
class DeditecRelais8(USBResource):
    index = attr.ib(default=None, validator=attr.validators.instance_of(int))
    invert = attr.ib(default=False, validator=attr.validators.instance_of(bool))

    def __attrs_post_init__(self):
        self.match['ID_VENDOR'] = 'DEDITEC'
        # Deditec does not set proper model/vendor IDs, so we use ID_MODEL instead
        self.match['ID_MODEL'] = 'DEDITEC_USB-OPT_REL-8'
        super().__attrs_post_init__()


@target_factory.reg_resource
@attr.s(eq=False)
class HIDRelay(USBResource):
    index = attr.ib(default=1, validator=attr.validators.instance_of(int))
    invert = attr.ib(default=False, validator=attr.validators.instance_of(bool))

    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("16c0", "05df"),  # dcttech USBRelay2
                         ("5131", "2007"),  # LC-US8
                         ]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class FTDIGPIO(USBResource):
    """This resource describes a single GPIO line on an FTDI bit-bang interface."""

    index = attr.ib(
        default=0,
        converter=int,
        validator=attr.validators.and_(
            attr.validators.instance_of(int),
            attr.validators.ge(0),
            attr.validators.le(7),
        ),
    )
    interface = attr.ib(
        default=1,
        converter=int,
        validator=attr.validators.and_(
            attr.validators.instance_of(int),
            attr.validators.ge(1),
        ),
    )
    invert = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    direction = attr.ib(default="out", validator=attr.validators.in_(("in", "out")))

    def __attrs_post_init__(self):
        self.match["DEVTYPE"] = "usb_device"
        super().__attrs_post_init__()

    def filter_match(self, device):
        match = (
            device.properties.get("ID_VENDOR_ID"),
            device.properties.get("ID_MODEL_ID"),
        )
        if match not in [("0403", "6010"),  # FT2232C/D/H Dual UART/FIFO IC
                         ("0403", "6011"),  # FT4232H Quad UART/MPSSE IC
                         ("0403", "6014"),  # FT232HL/Q
                         ("0403", "6015"),  # FT-X series (FT230X, FT231X, FT234XD, ...)
                         ]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class USBFlashableDevice(USBResource):
    @property
    def devnode(self):
        if self.device is not None:
            return self.device.device_node
        return None

@target_factory.reg_resource
@attr.s(eq=False)
class LXAUSBMux(USBResource):
    """The LXAUSBMux describes an attached USBMux device,
    it is identified via USB using udev.
    """

    def __attrs_post_init__(self):
        self.match['ID_VENDOR_ID'] = '33f7'
        self.match['ID_MODEL_ID'] = '0001'
        super().__attrs_post_init__()

@target_factory.reg_resource
@attr.s(eq=False)
class USBDebugger(USBResource):
    def filter_match(self, device):
        match = (device.properties.get('ID_VENDOR_ID'), device.properties.get('ID_MODEL_ID'))

        if match not in [("0403", "6010"),  # FT2232C/D/H Dual UART/FIFO IC
                         ("0403", "6014"),  # FT232HL/Q
                         ("0483", "3748"),  # STLINK-V2
                         ("0483", "374b"),  # STLINK-V3
                         ("0483", "374e"),  # STLINK-V3
                         ("0483", "374f"),  # STLINK-V3
                         ("0483", "3754"),  # STLINK-V3
                         ("04b4", "f155"),  # KitProg3 CMSIS-DAP
                         ("15ba", "0003"),  # Olimex ARM-USB-OCD
                         ("15ba", "002b"),  # Olimex ARM-USB-OCD-H
                         ("15ba", "0004"),  # Olimex ARM-USB-TINY
                         ("15ba", "002a"),  # Olimex ARM-USB-TINY-H
                         # SEGGER J-Link IDs extracted from udev rules as shipped by the j-link driver package
                         # (https://www.segger.com/downloads/jlink/JLink_Linux_x86_64.tgz)
                         ("1366", "0101"),  # SEGGER J-Link
                         ("1366", "0102"),  # SEGGER J-Link
                         ("1366", "0103"),  # SEGGER J-Link
                         ("1366", "0104"),  # SEGGER J-Link
                         ("1366", "0105"),  # SEGGER J-Link
                         ("1366", "0107"),  # SEGGER J-Link
                         ("1366", "0108"),  # SEGGER J-Link
                         ("1366", "1001"),  # SEGGER J-Link
                         ("1366", "1002"),  # SEGGER J-Link
                         ("1366", "1003"),  # SEGGER J-Link
                         ("1366", "1004"),  # SEGGER J-Link
                         ("1366", "1005"),  # SEGGER J-Link
                         ("1366", "1006"),  # SEGGER J-Link
                         ("1366", "1007"),  # SEGGER J-Link
                         ("1366", "1008"),  # SEGGER J-Link
                         ("1366", "1009"),  # SEGGER J-Link
                         ("1366", "100a"),  # SEGGER J-Link
                         ("1366", "100b"),  # SEGGER J-Link
                         ("1366", "100c"),  # SEGGER J-Link
                         ("1366", "100d"),  # SEGGER J-Link
                         ("1366", "100e"),  # SEGGER J-Link
                         ("1366", "100f"),  # SEGGER J-Link
                         ("1366", "1010"),  # SEGGER J-Link
                         ("1366", "1011"),  # SEGGER J-Link
                         ("1366", "1012"),  # SEGGER J-Link
                         ("1366", "1013"),  # SEGGER J-Link
                         ("1366", "1014"),  # SEGGER J-Link
                         ("1366", "1015"),  # SEGGER J-Link
                         ("1366", "1016"),  # SEGGER J-Link
                         ("1366", "1017"),  # SEGGER J-Link
                         ("1366", "1018"),  # SEGGER J-Link
                         ("1366", "1019"),  # SEGGER J-Link
                         ("1366", "101a"),  # SEGGER J-Link
                         ("1366", "101b"),  # SEGGER J-Link
                         ("1366", "101c"),  # SEGGER J-Link
                         ("1366", "101d"),  # SEGGER J-Link
                         ("1366", "101e"),  # SEGGER J-Link
                         ("1366", "101f"),  # SEGGER J-Link
                         ("1366", "1020"),  # SEGGER J-Link
                         ("1366", "1021"),  # SEGGER J-Link
                         ("1366", "1022"),  # SEGGER J-Link
                         ("1366", "1023"),  # SEGGER J-Link
                         ("1366", "1024"),  # SEGGER J-Link
                         ("1366", "1025"),  # SEGGER J-Link
                         ("1366", "1026"),  # SEGGER J-Link
                         ("1366", "1027"),  # SEGGER J-Link
                         ("1366", "1028"),  # SEGGER J-Link
                         ("1366", "1029"),  # SEGGER J-Link
                         ("1366", "102a"),  # SEGGER J-Link
                         ("1366", "102b"),  # SEGGER J-Link
                         ("1366", "102c"),  # SEGGER J-Link
                         ("1366", "102d"),  # SEGGER J-Link
                         ("1366", "102e"),  # SEGGER J-Link
                         ("1366", "102f"),  # SEGGER J-Link
                         ("1366", "1050"),  # SEGGER J-Link
                         ("1366", "1051"),  # SEGGER J-Link
                         ("1366", "1052"),  # SEGGER J-Link
                         ("1366", "1053"),  # SEGGER J-Link
                         ("1366", "1054"),  # SEGGER J-Link
                         ("1366", "1055"),  # SEGGER J-Link
                         ("1366", "1056"),  # SEGGER J-Link
                         ("1366", "1057"),  # SEGGER J-Link
                         ("1366", "1058"),  # SEGGER J-Link
                         ("1366", "1059"),  # SEGGER J-Link
                         ("1366", "105a"),  # SEGGER J-Link
                         ("1366", "105b"),  # SEGGER J-Link
                         ("1366", "105c"),  # SEGGER J-Link
                         ("1366", "105d"),  # SEGGER J-Link
                         ("1366", "105e"),  # SEGGER J-Link
                         ("1366", "105f"),  # SEGGER J-Link
                         ("1366", "1060"),  # SEGGER J-Link
                         ("1366", "1061"),  # SEGGER J-Link
                         ("1366", "1062"),  # SEGGER J-Link
                         ("1366", "1063"),  # SEGGER J-Link
                         ("1366", "1064"),  # SEGGER J-Link
                         ("1366", "1065"),  # SEGGER J-Link
                         ("1366", "1066"),  # SEGGER J-Link
                         ("1366", "1067"),  # SEGGER J-Link
                         ("1366", "1068"),  # SEGGER J-Link
                         ("1366", "1069"),  # SEGGER J-Link
                         ("1366", "106a"),  # SEGGER J-Link
                         ("1366", "106b"),  # SEGGER J-Link
                         ("1366", "106c"),  # SEGGER J-Link
                         ("1366", "106d"),  # SEGGER J-Link
                         ("1366", "106e"),  # SEGGER J-Link
                         ("1366", "106f"),  # SEGGER J-Link
                         ("064b", "0617"),  # Analog Devices ICE-1000 Emulator
                         ("064b", "2500"),  # Analog Devices ICE-1500 Emulator
                         ("064b", "0283"),  # Analog Devices ICE-2000 Emulator
                         ("064b", "2503"),  # Analog Devices Onboard Debug Agent
                         ("064b", "2504"),  # Analog Devices Onboard Debug Agent
                         ("064b", "2507"),  # Analog Devices Onboard Debug Agent
                         ("064b", "2508"),  # Analog Devices Onboard Debug Agent
                         ("064b", "250a"),  # Analog Devices Onboard Debug Agent
                         ("064b", "250c"),  # Analog Devices Onboard Debug Agent
                         ("064b", "250d"),  # Analog Devices Onboard Debug Agent
                         ]:
            return False

        return super().filter_match(device)

@target_factory.reg_resource
@attr.s(eq=False)
class MatchedSysfsGPIO(USBResource):
    """The MatchedSysfsGPIO described a SysfsGPIO matched by Udev

    Args:
        pin (int): gpio pin number within the matched gpiochip.
        invert (bool): optional, whether the logic level is inverted (active-low)"""
    pin = attr.ib(default=None, validator=attr.validators.instance_of(int))
    invert = attr.ib(default=False, validator=attr.validators.instance_of(bool))
    index = None

    def __attrs_post_init__(self):
        self.match['SUBSYSTEM'] = 'gpio'
        super().__attrs_post_init__()

    def filter_match(self, device):
        # Filter out the char device
        if device.properties.get('DEVNAME') is not None:
            return False
        return super().filter_match(device)

    def update(self):
        super().update()
        if self.device is not None:
            if self.pin >= int(self.read_attr('ngpio')):
                raise ValueError("MatchedSysfsGPIO pin out of bound")
            self.index = int(self.read_attr('base')) + self.pin
        else:
            self.index = None

@target_factory.reg_resource
@attr.s(eq=False)
class FTDIMPSSE(USBResource):
    """This resource describes an FTDI interface used in MPSSE mode."""

    def __attrs_post_init__(self):
        self.match["DEVTYPE"] = "usb_device"
        super().__attrs_post_init__()

    @property
    def serial(self):
        device = self._get_usb_device()
        if device:
            return device.properties.get('ID_SERIAL_SHORT')

        return None

    def filter_match(self, device):
        match = (
            device.properties.get("ID_VENDOR_ID"),
            device.properties.get("ID_MODEL_ID"),
        )
        if match not in [("0403", "6010"),  # FT2232C/D Dual UART/FIFO IC
                         ("0403", "6011"),  # FT4232H Quad UART/MPSSE IC
                         ]:
            return False

        return super().filter_match(device)
