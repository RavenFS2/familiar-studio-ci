"""One unencodable character must not kill a command.

Windows consoles outside en-US run a legacy code page — cp1251 on a Russian
install — and encoding to it raises for any character the page has no slot for.
Click's help text carries ``\u2192``, so on such a machine ``omnigent debug
--help`` died with ``UnicodeEncodeError`` before printing a single line, and the
crash handler then hit the same wall while reporting it.

These tests reproduce that console rather than the platform: a cp1251
``TextIOWrapper`` raises identically everywhere, so the regression is pinned on
Linux CI too — which is where it would otherwise never be noticed.
"""

from __future__ import annotations

import io

import pytest

from omnigent.cli import _make_console_output_lossy

#: The character that actually broke it, straight from the help text.
_ARROW = "\u2192"


def _cp1251_stream() -> io.TextIOWrapper:
    """Return a text stream that behaves like a Russian Windows console.

    :returns: A cp1251-encoded wrapper over an in-memory buffer.
    """
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1251")


def test_the_unfixed_stream_really_does_raise() -> None:
    """Guard the premise: without the fix this write is fatal.

    If this ever stops raising, the other tests would pass vacuously and the
    protection could be deleted unnoticed.
    """
    stream = _cp1251_stream()
    with pytest.raises(UnicodeEncodeError):
        stream.write(f"a {_ARROW} b")
        stream.flush()


def test_lossy_console_writes_instead_of_raising(monkeypatch: pytest.MonkeyPatch) -> None:
    """After the fix the write completes, with the glyph degraded.

    :param monkeypatch: Pytest fixture used to install the fake console.
    """
    stream = _cp1251_stream()
    monkeypatch.setattr("sys.stdout", stream)
    _make_console_output_lossy()
    stream.write(f"a {_ARROW} b")
    stream.flush()
    assert stream.buffer.getvalue() == b"a ? b"


def test_utf8_streams_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A console that can already encode everything keeps strict errors.

    Silently downgrading a capable stream would hide genuine encoding bugs on
    the majority of machines to help the minority.

    :param monkeypatch: Pytest fixture used to install the fake console.
    """
    stream = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr("sys.stdout", stream)
    _make_console_output_lossy()
    assert stream.errors == "strict"
    stream.write(_ARROW)
    stream.flush()
    assert stream.buffer.getvalue() == _ARROW.encode("utf-8")


def test_a_stream_that_cannot_be_reconfigured_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Startup must not fail because a caller wrapped our streams.

    Test runners and subprocess plumbing routinely replace stdout with objects
    that have no ``reconfigure``; that is not an error worth aborting for.

    :param monkeypatch: Pytest fixture used to install the fake console.
    """

    class _Plain:
        """A minimal stand-in with no ``reconfigure`` method."""

        encoding = "cp1251"

    monkeypatch.setattr("sys.stdout", _Plain())
    _make_console_output_lossy()


def test_a_refusing_reconfigure_is_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stream that rejects the call must not take the process down with it.

    :param monkeypatch: Pytest fixture used to install the fake console.
    """

    class _Refuses:
        """A stand-in whose ``reconfigure`` always fails."""

        encoding = "cp1251"

        def reconfigure(self, **kwargs: object) -> None:
            """Reject every reconfiguration.

            :param kwargs: Ignored.
            :raises ValueError: Always.
            """
            raise ValueError("closed")

    monkeypatch.setattr("sys.stderr", _Refuses())
    _make_console_output_lossy()
