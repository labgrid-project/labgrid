import attr
from pexpect import TIMEOUT
import serial
import serial.rfc2217

from ..factory import target_factory
from ..protocol import ConsoleProtocol
from .common import Driver
from .consoleexpectmixin import ConsoleExpectMixin
from ..util.proxy import proxymanager
from ..resource import SerialPort


# TODO: drop once https://github.com/pyserial/pyserial/commit/911a0b8c110f3d3513bab67e64d95d1310517454
# is part of a pyserial release
class _RFC2217Serial(serial.rfc2217.Serial):
    """serial.rfc2217.Serial whose timeout setter does not renegotiate the port.

    SerialBase.timeout calls _reconfigure_port() on every store, which for
    RFC2217 means a full round of subnegotiations and a 50 ms wait per read.
    """

    @property
    def timeout(self):
        return self._timeout

    @timeout.setter
    def timeout(self, timeout):
        if timeout is not None:
            try:
                timeout + 1
            except TypeError:
                raise ValueError(f"Not a valid timeout: {timeout!r}")
            if timeout < 0:
                raise ValueError(f"Not a valid timeout: {timeout!r}")
        self._timeout = timeout

    # TODO: drop once https://github.com/pyserial/pyserial/issues/911 is fixed
    # in a pyserial release
    def _telnet_process_subnegotiation(self, suboption):
        """Ignore a COM-PORT-OPTION answer for an option with no request
        outstanding.

        ser2net sometimes repeats its port settings right after the client
        sets them, SERVER_SET_CONTROL included, before the client has sent
        its first SET_CONTROL.  pySerial's check_answer() then does
        len(None) on that option's unset value, the TypeError kills the
        reader thread, and the next request that waits for an answer times
        out (e.g. "timeout while waiting for option 'purge'" from
        reset_input_buffer()).  An answer only means something for a
        request in flight, so drop the others.
        """
        if suboption[0:1] == serial.rfc2217.COM_PORT_OPTION:
            for item in self._rfc2217_options.values():
                if item.ack_option == suboption[1:2]:
                    if item.state != serial.rfc2217.REQUESTED:
                        return
                    break
        super()._telnet_process_subnegotiation(suboption)


@target_factory.reg_driver
@attr.s(eq=False)
class SerialDriver(ConsoleExpectMixin, Driver, ConsoleProtocol):
    """
    Driver implementing the ConsoleProtocol interface over a SerialPort connection
    """
    bindings = {"port": {"SerialPort", "NetworkSerialPort"}, }

    txdelay = attr.ib(default=0.0, validator=attr.validators.instance_of(float))
    txchunk = attr.ib(default=1, validator=attr.validators.instance_of(int))
    timeout = attr.ib(default=3.0, validator=attr.validators.instance_of(float))
    linesep = attr.ib(default="\n", validator=attr.validators.instance_of(str))

    def __attrs_post_init__(self):
        super().__attrs_post_init__()
        if isinstance(self.port, SerialPort):
            self.serial = serial.Serial()
        else:
            if self.port.protocol == "rfc2217":
                self.serial = _RFC2217Serial()
            elif self.port.protocol == "raw":
                self.serial = serial.serial_for_url("socket://", do_not_open=True)
            else:
                raise Exception("SerialDriver: unknown protocol")
        self.status = 0

    def on_activate(self):
        if isinstance(self.port, SerialPort):
            self.serial.port = self.port.port
            self.serial.baudrate = self.port.speed
        else:
            host, port = proxymanager.get_host_and_port(self.port)
            if self.port.protocol == "rfc2217":
                self.serial.port = f"rfc2217://{host}:{port}?ign_set_control&timeout={self.timeout}"
            elif self.port.protocol == "raw":
                self.serial.port = f"socket://{host}:{port}/"
            else:
                raise Exception("SerialDriver: unknown protocol")
            self.serial.baudrate = self.port.speed
        self.open()

    def on_deactivate(self):
        self.close()

    @Driver.check_bound
    def get_export_vars(self):
        export_vars = {
            "speed": str(self.port.speed)
        }
        if isinstance(self.port, SerialPort):
            export_vars["port"] = self.port.port
        else:
            host, port = proxymanager.get_host_and_port(self.port)
            export_vars["host"] = host
            export_vars["port"] = str(port)
            export_vars["protocol"] = self.port.protocol
        return export_vars

    def _read(self, size: int = 1, timeout: float = 0.0, max_size: int = None):
        """
        Reads 'size' or more bytes from the serialport

        Keyword Arguments:
        size -- amount of bytes to read, defaults to 1
        max_size -- maximal amount of bytes to read, values 'None' or '0' do not restrict the read
                    length, defaults to None
        if size == max_size: read and return exactly size = max_size bytes
        """
        reading = max(size, self.serial.in_waiting)
        if max_size:  # limit reading to max_size if provided
            reading = min(reading, max_size)
        self.serial.timeout = timeout
        res = self.serial.read(reading)
        if not res:
            raise TIMEOUT(f"Timeout of {timeout:.2f} seconds exceeded or connection closed by peer")
        return res

    def _write(self, data: bytes):
        """
        Writes 'data' to the serialport

        Arguments:
        data -- data to write, must be bytes
        """
        return self.serial.write(data)

    def open(self):
        """Opens the serialport, does nothing if it is already open"""
        if not self.status:
            try:
                self.serial.open()
            except serial.SerialException as e:
                raise serial.SerialException(
                    f"Could not open serial port {self.serial.port}: {str(e)}") from e

            self.status = 1

    def close(self):
        """Closes the serialport, does nothing if it is already closed"""
        if self.status:
            self.serial.close()
            self.status = 0

    def __str__(self):
        return f"SerialDriver({self.target.name})"
