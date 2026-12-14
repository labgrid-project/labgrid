""" Tested with TP Link KP303, and should be compatible with any strip supported by kasa """

import asyncio

from kasa import DeviceConfig
from kasa.iot import IotStrip

PORT = 9999


def _get_strip(host, port):
    return IotStrip(host, config=DeviceConfig(host=host, port_override=port))


async def _power_set(host, port, index, value):
    """We embed the coroutines in an `async` function to minimise calls to `asyncio.run`"""
    index = int(index)
    strip = _get_strip(host, port)
    await strip.update()
    assert (
        len(strip.children) > index
    ), "Trying to access non-existant plug socket on strip"
    if value is True:
        await strip.children[index].turn_on()
    elif value is False:
        await strip.children[index].turn_off()


def power_set(host, port, index, value):
    asyncio.run(_power_set(host, port, index, value))


def power_get(host, port, index):
    index = int(index)
    strip = _get_strip(host, port)
    asyncio.run(strip.update())
    assert (
        len(strip.children) > index
    ), "Trying to access non-existant plug socket on strip"
    return strip.children[index].is_on
