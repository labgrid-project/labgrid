"""Verified Telnet power control for WTI NPS, IPS and NBB switches."""

import re
from urllib.parse import unquote, urlsplit

from ..exception import ExecutionError

TIMEOUT = 10.0
PROMPT = rb"(?:NPS|IPS|NBB)> "


def _expect_prompt(connection):
    index, _, response = connection.expect([PROMPT], TIMEOUT)
    if index < 0:
        raise ExecutionError("Timed out waiting for WTI prompt")
    return response


def _get_status(connection, outlet):
    connection.write(b"/S\r\n")
    response = _expect_prompt(connection)
    # Match the outlet number and the state in their table columns.
    rows = re.findall(
        rb"^[ \t]*(\d+)[ \t]*\|[^|\r\n]*\|[ \t]*(ON|OFF)[ \t]*(?:\||\r?$)",
        response,
        re.MULTILINE,
    )
    states = [state for index, state in rows if int(index) == outlet]
    if len(states) != 1:
        raise ExecutionError(f"No unambiguous WTI status for outlet {outlet}")
    return states[0] == b"ON"


def _request(host, index, value=None):
    from telnetlib3 import Telnet

    outlet = int(index)
    if not 1 <= outlet <= 8:
        raise ValueError("WTI outlet index must be between 1 and 8")

    url = urlsplit(host)
    if url.scheme != "telnet" or not url.hostname:
        raise ValueError("WTI host must be a telnet:// URL")
    password = unquote(url.password or "")
    if "\r" in password or "\n" in password:
        raise ValueError("WTI password must be a single line")

    try:
        with Telnet(url.hostname, url.port or 23, timeout=TIMEOUT) as connection:
            if password:
                connection.write(password.encode("utf-8") + b"\r\n")
            _expect_prompt(connection)
            try:
                if value is not None:
                    command = "On" if value else "Off"
                    connection.write(f"/{command} {outlet}\r\n".encode("ascii"))
                    _expect_prompt(connection)
                state = _get_status(connection, outlet)
                if value is not None and state != value:
                    raise ExecutionError("WTI outlet did not reach requested state")
                return state
            finally:
                # Let the switch release its command session before reconnecting.
                try:
                    connection.write(b"/X\r\n")
                    connection.expect([], TIMEOUT)
                except (OSError, EOFError):
                    pass
    except (OSError, EOFError) as exc:
        raise ExecutionError("WTI connection failed") from exc


def power_set(host, port, index, value):
    _request(host, index, value)


def power_get(host, port, index):
    return _request(host, index)
