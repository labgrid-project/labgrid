import io
import json

import pytest

from labgrid.util.qmp import QMPError, QMPMonitor


def _make_monitor(extra_responses):
    lines = [
        {"QMP": {"version": {"qemu": {"major": 8, "minor": 2, "micro": 0}}}},
        {"return": {}},
        *extra_responses,
    ]
    payload = "".join(json.dumps(line) + "\n" for line in lines).encode("utf-8")
    return QMPMonitor(io.BytesIO(payload), io.BytesIO())


def test_qmp_execute_error_dict():
    monitor = _make_monitor(
        [
            {
                "error": {
                    "class": "CommandNotFound",
                    "desc": "The command foo has not been found",
                }
            }
        ]
    )

    with pytest.raises(QMPError) as exc_info:
        monitor.execute("foo")

    assert exc_info.value.msg == "CommandNotFound: The command foo has not been found"


def test_qmp_execute_error_fallback():
    monitor = _make_monitor([{"error": {"desc": "unexpected error"}}])

    with pytest.raises(QMPError) as exc_info:
        monitor.execute("foo")

    assert exc_info.value.msg == "{'desc': 'unexpected error'}"
