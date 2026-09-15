"""Both acceptance and delivery must refuse artifacts changed while being hashed."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.runner.acceptance_execution import observe_artifact
from omnigent.runner.artifact_observation import observe_file
from omnigent.runner.delivery_receipt_prep import ReceiptPreparationError, prepare_artifacts


@pytest.mark.parametrize("consumer", ["acceptance", "receipt"])
@pytest.mark.parametrize("mutation", ["rewrite", "replace"])
def test_changed_file_is_not_attested(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    consumer: str,
    mutation: str,
) -> None:
    target = tmp_path / "artifact.txt"
    target.write_bytes(b"original")
    replacement = tmp_path / "replacement.txt"
    replacement.write_bytes(b"replaced")
    original_open = Path.open
    changed = False

    @contextmanager
    def changing_reader(path, *args, **kwargs):
        nonlocal changed
        with original_open(path, *args, **kwargs) as handle:

            def read(size=-1):
                nonlocal changed
                value = handle.read(size)
                if value and not changed:
                    changed = True
                    if mutation == "rewrite":
                        target.write_bytes(b"changed-and-longer")
                    else:
                        replacement.replace(target)
                return value

            yield SimpleNamespace(read=read, fileno=handle.fileno)

    def open_file(path, *args, **kwargs):
        if path == target and args and args[0] == "rb":
            return changing_reader(path, *args, **kwargs)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    if consumer == "acceptance":
        observation = observe_artifact({"path": "artifact.txt"}, workspace=tmp_path)
        assert observation.outcome == "not_evaluated"
        if mutation == "rewrite":
            assert "artifact changed during observation" in observation.detail["reason"]
    else:
        message = "artifact changed during observation" if mutation == "rewrite" else None
        with pytest.raises(ReceiptPreparationError, match=message):
            prepare_artifacts([{"path": "artifact.txt"}], workspace=tmp_path)
    assert changed


def test_path_ctime_difference_does_not_reject_stable_windows_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "stable.txt"
    target.write_bytes(b"stable")
    original_stat = Path.stat

    def stat_with_creation_time(path, *args, **kwargs):
        actual = original_stat(path, *args, **kwargs)
        return SimpleNamespace(
            st_dev=actual.st_dev,
            st_ino=actual.st_ino,
            st_size=actual.st_size,
            st_mtime_ns=actual.st_mtime_ns,
            st_ctime_ns=actual.st_ctime_ns - 1000000,
        )

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat_with_creation_time)
        size, digest = observe_file(target)
    assert size == 6
    assert len(digest) == 64
