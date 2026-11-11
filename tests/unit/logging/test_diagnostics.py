"""Rate-limited, redacted stderr diagnostics."""

import io
import sys

from syncope.logging._diagnostics import Diagnostics
from syncope.logging._redaction import REDACTED, Redactor


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_diagnostics_redact_secrets(monkeypatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    diagnostics = Diagnostics(Redactor(["secret-token"]))
    assert diagnostics.report("test", "value secret-token leaked")
    assert "secret-token" not in stream.getvalue()
    assert REDACTED in stream.getvalue()


def test_diagnostics_rate_limit_and_suppressed_count(monkeypatch) -> None:
    stream = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stream)
    clock = _Clock()
    diagnostics = Diagnostics(Redactor([]), interval=5.0, clock=clock)

    assert diagnostics.report("overflow", "first")
    clock.now += 1.0
    assert not diagnostics.report("overflow", "second")
    assert not diagnostics.report("overflow", "third")
    clock.now += 10.0
    assert diagnostics.report("overflow", "fourth")

    text = stream.getvalue()
    assert text.count("first") == 1
    assert "second" not in text
    assert "third" not in text
    assert "fourth" in text
    assert "2 similar message(s) suppressed" in text


def test_diagnostics_ignore_a_broken_stderr(monkeypatch) -> None:
    class Broken:
        def write(self, text: str) -> int:
            raise OSError("broken")

        def flush(self) -> None:
            raise OSError("broken")

    monkeypatch.setattr(sys, "stderr", Broken())
    diagnostics = Diagnostics(Redactor([]))
    assert not diagnostics.report("test", "message")
