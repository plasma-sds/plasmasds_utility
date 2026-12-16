import errno
import logging
import os
import stat
import subprocess
import sys
import threading

import pytest

from plasmasds_utility import PathError, _files


def leftovers(directory):
    return [p.name for p in directory.iterdir() if p.name.endswith(".part")]


def test_writing_moves_the_file_into_place(home):
    target = home / "a.bin"
    with _files.writing(target) as partial:
        partial.file.write(b"data")
        assert not target.exists()  # not visible until complete
    assert target.read_bytes() == b"data"
    assert leftovers(home) == []


def test_writing_sets_the_mtime(home):
    target = home / "a.bin"
    with _files.writing(target) as partial:
        partial.file.write(b"x")
        partial.mtime = 1519422481
    assert target.stat().st_mtime == 1519422481


def test_writing_replaces_an_existing_file(home):
    target = home / "a.bin"
    target.write_bytes(b"old")
    with _files.writing(target) as partial:
        partial.file.write(b"new")
    assert target.read_bytes() == b"new"


def test_failure_keeps_the_old_file_and_no_temporary(home):
    target = home / "a.bin"
    target.write_bytes(b"old")
    with pytest.raises(RuntimeError), _files.writing(target) as partial:
        partial.file.write(b"half")
        raise RuntimeError("interrupted")
    assert target.read_bytes() == b"old"
    assert leftovers(home) == []


class FullDisk:
    """A file object whose writes fail like a full disk."""

    def __init__(self, fd, mode):
        os.close(fd)

    def write(self, data):
        raise OSError(28, "No space left on device")

    def tell(self):
        return 0

    def flush(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_write_failure_is_a_path_error_and_leaves_nothing(home, monkeypatch):
    monkeypatch.setattr(_files.os, "fdopen", FullDisk)
    target = home / "a.bin"
    target.write_bytes(b"old")
    with pytest.raises(PathError, match=r"cannot write .*No space left"):
        with _files.writing(target) as partial:
            partial.file.write(b"data")
    assert target.read_bytes() == b"old"
    assert leftovers(home) == []


def test_failed_move_is_a_path_error_and_leaves_nothing(home, monkeypatch):
    def refuse(*args):
        raise PermissionError("target is locked")

    monkeypatch.setattr(_files.os, "replace", refuse)
    target = home / "a.bin"
    with pytest.raises(PathError, match="target is locked"):
        with _files.writing(target) as partial:
            partial.file.write(b"data")
    assert leftovers(home) == []


def test_failed_create_is_a_path_error(home, monkeypatch):
    def refuse(*args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(_files, "_create", refuse)
    with pytest.raises(PathError, match="read-only directory"):
        with _files.writing(home / "a.bin"):
            pass


def test_failing_utime_only_warns(home, monkeypatch, caplog):
    def refuse(*args, **kwargs):
        raise PermissionError("not allowed here")

    monkeypatch.setattr(_files.os, "utime", refuse)
    target = home / "a.bin"
    with caplog.at_level(logging.WARNING, logger="plasmasds_utility"):
        with _files.writing(target) as partial:
            partial.file.write(b"x")
            partial.mtime = 1519422481
    assert target.read_bytes() == b"x"
    assert "cannot set the modification time" in caplog.text


def test_make_parent_creates_directories(home):
    target = home / "a" / "b" / "c.bin"
    _files.make_parent(target)
    assert target.parent.is_dir()


def test_make_parent_reports_a_file_in_the_way(home):
    (home / "file").write_text("x", encoding="utf-8")
    with pytest.raises(PathError, match="cannot create the directory"):
        _files.make_parent(home / "file" / "c.bin")


posix_only = pytest.mark.skipif(os.name == "nt", reason="no POSIX permissions")


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


@posix_only
@pytest.mark.parametrize(
    ("umask", "mode"), [(0o022, 0o644), (0o002, 0o664), (0o027, 0o640)]
)
def test_new_files_get_the_mode_of_any_new_file(home, umask, mode):
    # tempfile would give 0o600, which a shared group folder cannot read (#25).
    previous = os.umask(umask)
    try:
        with _files.writing(home / "a.bin") as partial:
            partial.file.write(b"data")
    finally:
        os.umask(previous)
    assert mode_of(home / "a.bin") == mode


def test_temporary_names_are_retried_when_taken(home, monkeypatch):
    tokens = iter(["0000", "0000", "1111"])
    monkeypatch.setattr(_files.secrets, "token_hex", lambda n: next(tokens))
    (home / ".a.bin.0000.part").write_bytes(b"someone else's")
    with _files.writing(home / "a.bin") as partial:
        partial.file.write(b"data")
    assert (home / "a.bin").read_bytes() == b"data"
    assert (home / ".a.bin.0000.part").read_bytes() == b"someone else's"


HOLD_LOCK = """
import sys
from pathlib import Path
from plasmasds_utility import _files
try:
    with _files.locked(Path(sys.argv[1])):
        print("locked", flush=True)
        sys.stdin.read()
except _files.FileInUseError:
    print("in use", flush=True)
"""


@pytest.fixture
def other_process():
    """Start a process that takes the lock of a target and holds it until stopped.

    Returns the process, or None if the lock was in use.
    """
    started = []

    def start(target):
        child = subprocess.Popen(
            [sys.executable, "-c", HOLD_LOCK, str(target)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        started.append(child)
        answer = child.stdout.readline()
        assert answer in ("locked\n", "in use\n")
        return child if answer == "locked\n" else None

    yield start
    for child in started:
        child.kill()
        child.wait()


def test_lock_file_is_removed_on_release(home):
    target = home / "a.bin"
    with _files.locked(target):
        assert _files.lock_path(target).exists()
    assert list(home.iterdir()) == []


def test_lock_held_by_another_process_is_refused(home, other_process):
    target = home / "a.bin"
    assert other_process(target) is not None
    with pytest.raises(_files.FileInUseError, match="another process") as error:
        with _files.locked(target):
            pass
    assert not isinstance(error.value, OSError)  # not a transfer failure to retry


def test_lock_is_free_once_the_other_process_ends(home, other_process):
    target = home / "a.bin"
    child = other_process(target)
    assert child is not None
    child.kill()
    child.wait()
    with _files.locked(target):
        pass
    assert list(home.iterdir()) == []


def test_lock_held_by_another_thread_is_refused(home, other_process):
    target = home / "a.bin"
    errors = []

    def second():
        try:
            with _files.locked(target):
                pass
        except _files.FileInUseError as error:
            errors.append(error)

    with _files.locked(target):
        thread = threading.Thread(target=second)
        thread.start()
        thread.join()
        assert len(errors) == 1
        # The refused attempt left the lock file alone: it is still locked.
        assert other_process(target) is None


@posix_only  # Windows cannot remove an open file
def test_lock_is_taken_again_after_its_file_was_replaced(home, monkeypatch):
    # A holder removes the lock file on release; whoever opened it just before
    # must lock the file now at that path, not the removed one.
    target = home / "a.bin"
    path = _files.lock_path(target)
    try_lock = _files._try_lock
    calls = []

    def replaced_first(fd):
        calls.append(fd)
        if len(calls) == 1:
            path.unlink()
            path.write_bytes(b"")
        try_lock(fd)

    monkeypatch.setattr(_files, "_try_lock", replaced_first)
    with _files.locked(target):
        assert len(calls) == 2
        assert os.fstat(calls[1]).st_ino == path.stat().st_ino


def test_file_system_without_locks_only_warns(home, monkeypatch, caplog):
    def unsupported(fd):
        raise OSError(errno.ENOLCK, "No locks available")

    monkeypatch.setattr(_files, "_try_lock", unsupported)
    target = home / "a.bin"
    with caplog.at_level(logging.WARNING, logger="plasmasds_utility"):
        with _files.locked(target):
            pass
    assert "does not support locks" in caplog.text
    assert list(home.iterdir()) == []


def test_lock_in_an_unwritable_place_is_a_path_error(home):
    with pytest.raises(PathError, match="cannot create the lock file"):
        with _files.locked(home / "missing" / "a.bin"):
            pass
