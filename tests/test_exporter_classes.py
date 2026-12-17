import contextlib
import inspect
from unittest import mock

import pytest

from labgrid.factory import target_factory
from labgrid.remote.exporter import exports
from labgrid.resource import adb, common, fastboot, lxaiobus, provider, udev, ykushpowerport

EXPORT_PARAMS = {
    "HTTPVideoStream": {"url": "http://example.com/stream"},
    "NetworkService": {"address": "192.0.2.1", "username": "root"},
    "RawSerialPort": {"port": "/dev/ttyUSB0"},
    "SNMPEthernetPort": {"switch": "switch", "interface": "1"},
    "SysfsGPIO": {"index": 0},
}

LOCAL_RESOURCE_MODULES = (adb, fastboot, lxaiobus, provider, udev, ykushpowerport)


@pytest.fixture
def mocked_local_resources():
    with contextlib.ExitStack() as stack:
        for module in LOCAL_RESOURCE_MODULES:
            for name, obj in list(vars(module).items()):
                if inspect.isclass(obj) and issubclass(obj, common.Resource):
                    stack.enter_context(mock.patch.object(module, name, mock.MagicMock(name=name)))
        yield


@pytest.mark.parametrize("local_cls", sorted(exports))
def test_export_maps_to_registered_resource(local_cls, mocked_local_resources):
    export_cls = exports[local_cls]
    export = export_cls({"cls": local_cls, "params": dict(EXPORT_PARAMS.get(local_cls, {}))})

    assert export.cls in target_factory.resources, (
        f"exporting {local_cls} announces unknown resource class {export.cls}"
    )
