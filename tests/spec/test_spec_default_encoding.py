"""Spec and skill loading must not depend on the process locale encoding.

A Windows host with a non-UTF-8 ANSI code page (for example ``cp1251``) decodes
``Path.read_text()`` with that code page, so a bundle whose config, prompt or
skill text is not pure ASCII fails to load at all. The probe runs in a
subprocess because ``EncodingWarning`` is only emitted when the interpreter
starts with ``-X warn_default_encoding``.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_NON_ASCII_BUNDLE = _REPO_ROOT / "examples" / "fs-lead"

_PROBE = """
import sys
import warnings
from pathlib import Path

import omnigent

package_root = str(Path(omnigent.__file__).resolve().parent)
offenders = []


def _record(message, category, filename, lineno, file=None, line=None):
    if not issubclass(category, EncodingWarning):
        return
    if str(Path(filename).resolve()).startswith(package_root):
        offenders.append(str(filename) + ':' + str(lineno))


warnings.simplefilter("always", EncodingWarning)
warnings.showwarning = _record

from omnigent.spec.parser import parse

spec = parse(Path(sys.argv[1]))
assert spec.name, "probe bundle must parse into a named spec"

if offenders:
    print(chr(10).join(sorted(set(offenders))))
    raise SystemExit(1)
"""


def _probe(bundle: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-X", "warn_default_encoding", "-c", _PROBE, str(bundle)],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
    )


def test_loading_a_non_ascii_bundle_never_falls_back_to_the_locale_encoding() -> None:
    """Every read on the spec/skill load path must name its encoding."""
    result = _probe(_NON_ASCII_BUNDLE)
    assert result.returncode == 0, (
        f"spec loading read a file without an explicit encoding:\n{result.stdout}\n{result.stderr}"
    )
