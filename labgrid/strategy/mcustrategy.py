"""Strategy for NXP robotics MCU targets driven over a debug probe.

Unlike the MPU strategies there is no PowerProtocol here. Boards such as
MR-VMU-Tropic or the MR-MCXN-T1 shields only have an OTG/serial console and an
MCU-Link probe, so the probe reset takes the place of a power cycle.
"""

import enum

import attr

from ..factory import target_factory
from ..step import step
from .common import Strategy, StrategyError


class Status(enum.Enum):
    unknown = 0
    off = 1
    flashed = 2
    shell = 3


@target_factory.reg_driver
@attr.s(eq=False)
class MCUStrategy(Strategy):
    """MCUStrategy - flash an MCU over a debug probe and reach its console.

    The ``flasher`` binding accepts either a LinkServerDriver (NXP LinkServer
    over MCU-Link, used for MR-MCXN-T1 and MR-VMU-Tropic) or a
    PyOCDFlashDriver (used for the MR-NavQ95 Cortex-M). Both provide
    ``flash()`` and ``reset()``.
    """

    bindings = {
        "flasher": {"LinkServerDriver", "PyOCDFlashDriver"},
        "console": "ConsoleProtocol",
        "shell": "ShellDriver",
    }

    status = attr.ib(default=Status.unknown)

    def __attrs_post_init__(self):
        super().__attrs_post_init__()

    @step(args=["status"])
    def transition(self, status, *, step):  # pylint: disable=redefined-outer-name
        if not isinstance(status, Status):
            status = Status[status]
        if status == Status.unknown:
            raise StrategyError(f"can not transition to {status}")
        elif status == self.status:
            step.skip("nothing to do")
            return  # nothing to do
        elif status == Status.off:
            # there is no switchable supply, so hold the target in reset
            self.target.deactivate(self.console)
            self.target.activate(self.flasher)
            self.flasher.reset()
        elif status == Status.flashed:
            self.target.activate(self.flasher)
            self.flasher.flash()
        elif status == Status.shell:
            self.transition(Status.flashed)
            self.target.activate(self.console)
            self.flasher.reset()
            self.target.activate(self.shell)
        else:
            raise StrategyError(
                f"no transition found from {self.status} to {status}"
            )
        self.status = status

    @step(args=["status"])
    def force(self, status, *, step):  # pylint: disable=redefined-outer-name
        if not isinstance(status, Status):
            status = Status[status]
        if status == Status.unknown:
            raise StrategyError(f"can not force state {status}")
        elif status == Status.off:
            self.target.deactivate(self.shell)
            self.target.activate(self.flasher)
        elif status == Status.flashed:
            self.target.activate(self.flasher)
        elif status == Status.shell:
            self.target.activate(self.flasher)
            self.target.activate(self.shell)
        else:
            raise StrategyError(f"not setup found for {status}")
        self.status = status
