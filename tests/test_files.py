import errno
import logging
import os
import stat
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

    def __init__(self, fd, mode, buffering=-1):
        os.close(fd)

    def write(self, data):
        raise OSError(28, "No space left on device")

    def tell(self):
        return 0

    def flush(self):
        pass

    def close(self):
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


@pytest.fixture
def file_size_limit():
    """Limit the size of files this process writes, like a disk that is full."""
    resource = pytest.importorskip("resource")
    import signal

    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    yield lambda size: resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))
    resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    signal.signal(signal.SIGXFSZ, handler)


DATA = bytes(range(256)) * 1000  # larger than the write buffer of any Python


@pytest.mark.parametrize("limit", [0, 1, 4096, len(DATA) // 2, len(DATA) - 1])
def test_full_disk_while_writing_is_a_path_error(home, file_size_limit, limit):
    target = home / "a.bin"
    target.write_bytes(b"old")
    file_size_limit(limit)
    try:
        with pytest.raises(PathError, match="cannot write"):
            with _files.writing(target) as partial:
                partial.file.write(DATA)
    finally:
        file_size_limit(2**62)
    assert target.read_bytes() == b"old"
    assert leftovers(home) == []


@pytest.mark.parametrize("limit", [0, 1, 4096, len(DATA) // 2, len(DATA) - 1])
def test_full_disk_while_resuming_is_a_path_error_that_keeps_a_prefix(
    home, file_size_limit, limit
):
    target = home / "a.bin"
    file_size_limit(limit)
    try:
        with pytest.raises(PathError, match="cannot write"):
            with _files.resuming(target, len(DATA), 5) as partial:
                partial.file.write(DATA)
    finally:
        file_size_limit(2**62)
    assert not target.exists()
    for path in _files.partial_files(target):
        assert DATA.startswith(path.read_bytes())
    with _files.resuming(target, len(DATA), 5) as partial:
        partial.file.write(DATA[partial.offset :])
    assert target.read_bytes() == DATA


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
    assert "are not kept apart" in caplog.text
    assert list(home.iterdir()) == []


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions, not root"
)
def test_read_only_lock_file_that_cannot_be_locked_only_warns(
    home, monkeypatch, caplog
):
    # NFS refuses an exclusive lock on a file opened read-only (EBADF): a lock
    # file left by another user then must not block the download.
    import fcntl

    try_lock = _files._try_lock

    def nfs(fd):
        if fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_RDONLY:
            raise OSError(errno.EBADF, "Bad file descriptor")
        try_lock(fd)

    monkeypatch.setattr(_files, "_try_lock", nfs)
    target = home / "a.bin"
    lock = _files.lock_path(target)
    lock.touch()
    lock.chmod(0o444)
    with caplog.at_level(logging.WARNING, logger="plasmasds_utility"):
        with _files.resuming(target, 3, 5) as resumed:
            resumed.file.write(b"abc")
    assert target.read_bytes() == b"abc"
    assert "are not kept apart" in caplog.text


def test_lock_file_that_cannot_be_removed_does_not_fail_the_write(home, monkeypatch):
    # In a shared folder with the sticky bit, say, the lock file of another
    # user can be locked but not removed.
    target = home / "a.bin"
    unlink = os.unlink

    def refuse_lock(path, *args, **kwargs):
        if os.fspath(path) == os.fspath(_files.lock_path(target)):
            raise PermissionError(errno.EPERM, "not yours", os.fspath(path))
        return unlink(path, *args, **kwargs)

    monkeypatch.setattr(_files.os, "unlink", refuse_lock)
    with _files.resuming(target, 10, 5) as resumed:
        resumed.file.write(b"0123456789")
    assert target.read_bytes() == b"0123456789"
    assert _files._held == set()


def test_lock_in_an_unwritable_place_is_a_path_error(home):
    with pytest.raises(PathError, match="cannot create the lock file"):
        with _files.locked(home / "missing" / "a.bin"):
            pass


BODY = bytes(range(256)) * 300  # 76800 bytes: more than two 32 kB blocks
MTIME = 1519422481
CUTS = [0, 1, 32767, 32768, 32769, 65536, len(BODY) - 1, len(BODY)]


def resume(target, body=BODY, mtime=MTIME):
    """Complete target from its partial file, writing the rest of body."""
    with _files.resuming(target, len(body), mtime) as partial:
        offset = partial.offset
        partial.file.write(body[offset:])
    return offset


def test_partial_file_is_named_after_the_server_version(home):
    path = _files.partial_path(home / "x.h5", 76800, 1519422481.0)
    assert path == home / ".x.h5.76800-1519422481.part"


@pytest.mark.parametrize("cut", CUTS)
def test_resumed_file_is_the_server_file(home, cut):
    target = home / "x.h5"
    _files.partial_path(target, len(BODY), MTIME).write_bytes(BODY[:cut])
    assert resume(target) == cut
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == MTIME
    assert list(home.iterdir()) == [target]  # no partial or lock file left


def test_partial_file_larger_than_the_server_file_is_discarded(home):
    target = home / "x.h5"
    _files.partial_path(target, len(BODY), MTIME).write_bytes(BODY + b"extra")
    assert resume(target) == 0
    assert target.read_bytes() == BODY


def test_partial_files_of_other_versions_are_removed(home):
    target = home / "x.h5"
    stale = [
        _files.partial_path(target, len(BODY), MTIME - 1),  # same size, older
        _files.partial_path(target, 5, MTIME),
        home / ".x.h5.0a1b2c3d.part",  # a temporary name of earlier versions
    ]
    for path in stale:
        path.write_bytes(b"other version" * 10)
    assert resume(target) == 0
    assert target.read_bytes() == BODY
    assert list(home.iterdir()) == [target]


def test_partial_files_of_a_longer_name_are_not_touched(home):
    # .x.h5.<size>-<mtime>.part belongs to x.h5, not to x.
    other = _files.partial_path(home / "x.h5", 10, MTIME)
    other.write_bytes(b"x.h5 data")
    (home / ".x.backup.part").write_bytes(b"not a partial file of x")
    resume(home / "x")
    assert other.read_bytes() == b"x.h5 data"
    assert (home / ".x.backup.part").exists()


def test_existing_partial_gives_the_version_in_its_name(home):
    target = home / "a.bin"
    assert _files.existing_partial(target) is None
    path = _files.partial_path(target, 10, 1519422481)
    path.write_bytes(b"0123")
    assert _files.existing_partial(target) == (path, 10, 1519422481, 4)


@pytest.mark.parametrize("content", [b"", b"x" * 11])
def test_existing_partial_with_nothing_to_continue_is_removed(home, content):
    target = home / "a.bin"
    path = _files.partial_path(target, 10, 5)
    path.write_bytes(content)
    assert _files.existing_partial(target) is None
    assert not path.exists()


def test_existing_partial_is_the_one_written_last(home):
    target = home / "a.bin"
    older = _files.partial_path(target, 10, 5)
    newer = _files.partial_path(target, 20, 3)
    older.write_bytes(b"old")
    newer.write_bytes(b"new")
    os.utime(older, (1000, 1000))
    os.utime(newer, (2000, 2000))
    assert _files.existing_partial(target)[0] == newer


def test_existing_partial_skips_temporary_files_and_other_targets(home):
    target = home / "a.bin"
    (home / ".a.bin.0123abcd.part").write_bytes(b"temporary")
    _files.partial_path(home / "a.bin.h5", 10, 5).write_bytes(b"other")
    assert _files.existing_partial(target) is None


def test_failure_keeps_the_partial_file_and_the_target(home):
    target = home / "x.h5"
    target.write_bytes(b"old")
    with pytest.raises(RuntimeError), _files.resuming(target, len(BODY), MTIME) as p:
        p.file.write(BODY[:1000])
        raise RuntimeError("interrupted")
    assert target.read_bytes() == b"old"
    partial = _files.partial_path(target, len(BODY), MTIME)
    assert partial.read_bytes() == BODY[:1000]
    assert not _files.lock_path(target).exists()
    assert resume(target) == 1000  # the next attempt continues it
    assert target.read_bytes() == BODY


def test_failure_before_any_data_leaves_nothing(home):
    target = home / "x.h5"
    with pytest.raises(KeyboardInterrupt), _files.resuming(target, 10, MTIME):
        raise KeyboardInterrupt
    assert list(home.iterdir()) == []


def test_incomplete_partial_file_is_not_moved_into_place(home):
    target = home / "x.h5"
    with pytest.raises(PathError, match="has 3 bytes, expected 10"):
        with _files.resuming(target, 10, MTIME) as partial:
            partial.file.write(b"abc")
    assert not target.exists()


@posix_only  # Windows cannot move or remove an open file
def test_partial_file_finished_by_someone_else_is_accepted(home):
    # Without a working lock, another process may move the partial file first.
    target = home / "x.h5"
    with _files.resuming(target, len(BODY), MTIME) as partial:
        partial.file.write(BODY)
        partial.file._file.flush()
        path = _files.partial_path(target, len(BODY), MTIME)
        os.utime(path, (MTIME, MTIME))
        os.replace(path, target)
    assert target.read_bytes() == BODY


@posix_only  # Windows cannot move an open file
def test_partial_file_moved_while_still_being_written_is_finished(home):
    # Another writer, not kept out by the lock, moves the partial file into
    # place halfway: the rest of this writer's data lands in the target.
    target = home / "x.h5"
    with _files.resuming(target, len(BODY), MTIME) as partial:
        partial.file.write(BODY[:40000])
        partial.file._file.flush()
        path = _files.partial_path(target, len(BODY), MTIME)
        os.utime(path, (MTIME, MTIME))
        os.replace(path, target)
        partial.file.write(BODY[40000:])
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == MTIME


@posix_only  # Windows cannot move an open file
def test_older_file_of_the_same_size_is_not_taken_for_the_result(home):
    target = home / "x.h5"
    with pytest.raises(PathError, match="removed by someone else"):
        with _files.resuming(target, 3, MTIME) as partial:
            partial.file.write(b"abc")
            os.unlink(_files.partial_path(target, 3, MTIME))
            target.write_bytes(b"old")
            os.utime(target, (MTIME - 100, MTIME - 100))
    assert target.read_bytes() == b"old"


@posix_only  # Windows cannot move or remove an open file
def test_partial_file_removed_by_someone_else_is_an_error(home):
    target = home / "x.h5"
    with pytest.raises(PathError, match="removed by someone else"):
        with _files.resuming(target, 3, MTIME) as partial:
            partial.file.write(b"abc")
            os.unlink(_files.partial_path(target, 3, MTIME))
    assert not target.exists()


@pytest.mark.skipif(
    os.name == "nt" or os.geteuid() == 0, reason="POSIX permissions, not root"
)
def test_read_only_leftovers_of_another_user_do_not_block_resuming(home):
    # A download of another user killed in a shared folder leaves a partial
    # file and a lock file this user may not write, but may remove.
    target = home / "a.bin"
    partial = _files.partial_path(target, 10, 5)
    partial.write_bytes(b"01234")
    lock = _files.lock_path(target)
    lock.touch()
    partial.chmod(0o444)
    lock.chmod(0o444)
    with _files.resuming(target, 10, 5) as resumed:
        resumed.file.write(b"0123456789"[resumed.offset :])
    assert target.read_bytes() == b"0123456789"
    assert not lock.exists()
    assert _files.partial_files(target) == []


@pytest.mark.parametrize(
    "name, mtime",
    [
        ("a.bin", None),
        pytest.param(
            "n" * 240,
            1519422481,
            marks=pytest.mark.skipif(os.name == "nt", reason="Windows path limit"),
        ),
    ],
    ids=["unknown_mtime", "long_name"],
)
def test_download_that_cannot_resume_writes_atomically(home, name, mtime):
    # No partial file name to resume from (the mtime is unknown, or the name
    # with it is too long): written from the start, and a failure leaves the
    # target and no partial file.
    target = home / name
    target.write_bytes(b"old")
    with pytest.raises(RuntimeError):
        with _files.resuming(target, 10, mtime) as resumed:
            resumed.file.write(b"01234")
            raise RuntimeError
    assert target.read_bytes() == b"old"
    assert [p.name for p in home.iterdir()] == [name]
    # What a download of this kind killed without warning leaves behind.
    (home / f".{name}.0123abcd.part").write_bytes(b"01")
    with _files.resuming(target, 10, mtime) as resumed:
        assert resumed.offset == 0
        resumed.file.write(b"0123456789")
    assert target.read_bytes() == b"0123456789"
    assert [p.name for p in home.iterdir()] == [name]
    if mtime is not None:
        assert target.stat().st_mtime == mtime


def test_resuming_refuses_a_target_locked_elsewhere(home, other_process):
    target = home / "x.h5"
    partial = _files.partial_path(target, len(BODY), MTIME)
    partial.write_bytes(BODY[:10])
    assert other_process(target) is not None
    with pytest.raises(_files.FileInUseError):
        resume(target)
    assert partial.read_bytes() == BODY[:10]  # not touched


@posix_only
@pytest.mark.parametrize(
    ("umask", "mode"), [(0o022, 0o644), (0o002, 0o664), (0o027, 0o640)]
)
def test_resumed_files_get_the_mode_of_any_new_file(home, umask, mode):
    previous = os.umask(umask)
    try:
        resume(home / "x.h5")
    finally:
        os.umask(previous)
    assert mode_of(home / "x.h5") == mode


def files_below(directory):
    return sorted(p.relative_to(directory).as_posix() for p in directory.rglob("*"))


@pytest.fixture
def leftover_tree(home):
    """A data folder with partial and lock files, and files that only look alike."""
    data = home / "data"
    for name, body in {
        "a/x.h5": b"data",
        "a/.x.h5.100-1519422481.part": b"partial",
        "a/.x.h5.lock": b"",
        "a/b/.y.5-6.part": b"partial",
        "a/.z.lock": b"",  # left by a process stopped before writing anything
        "a/.x.h5.0a1b2c3d.part": b"a temporary file of an HTTPS download",
        "a/.x.backup.part": b"not ours",
        "a/.notes.lock": b"not ours: not empty",
        "a/x.5-6.part": b"not hidden: a data file",
    }.items():
        path = data / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
    return data


OURS = ["a/.x.h5.100-1519422481.part", "a/.x.h5.lock", "a/.z.lock", "a/b/.y.5-6.part"]


def test_leftovers_are_removed_and_nothing_else(leftover_tree):
    before = files_below(leftover_tree)
    removed = _files.remove_leftovers(leftover_tree)
    assert [p.relative_to(leftover_tree).as_posix() for p in removed] == OURS
    assert files_below(leftover_tree) == [p for p in before if p not in OURS]


def test_dry_run_lists_the_leftovers_and_removes_nothing(leftover_tree):
    before = files_below(leftover_tree)
    found = _files.remove_leftovers(leftover_tree, dry_run=True)
    assert [p.relative_to(leftover_tree).as_posix() for p in found] == OURS
    assert files_below(leftover_tree) == before


def test_leftovers_of_running_downloads_are_kept(leftover_tree, other_process):
    assert other_process(leftover_tree / "a" / "x.h5") is not None
    with _files.locked(leftover_tree / "a" / "b" / "y"):  # in this process
        removed = _files.remove_leftovers(leftover_tree)
        assert (leftover_tree / "a" / "b" / ".y.5-6.part").exists()
    assert [p.relative_to(leftover_tree).as_posix() for p in removed] == ["a/.z.lock"]
    assert (leftover_tree / "a" / ".x.h5.100-1519422481.part").exists()


def test_leftovers_of_a_missing_folder(home):
    assert _files.remove_leftovers(home / "missing") == []


@posix_only  # links to folders need extra rights on Windows
def test_leftovers_in_linked_folders_are_removed_once(leftover_tree, home):
    # Data on another disk, linked in: downloads go there, and so do partials.
    disk = home / "disk"
    disk.mkdir()
    (disk / ".x.1-2.part").write_bytes(b"partial")
    (leftover_tree / "link").symlink_to(disk)
    (leftover_tree / "a" / "again").symlink_to(disk)
    removed = _files.remove_leftovers(leftover_tree)
    assert len([p for p in removed if p.name == ".x.1-2.part"]) == 1
    assert not (disk / ".x.1-2.part").exists()


@posix_only  # links to folders need extra rights on Windows
def test_link_to_a_parent_folder_is_not_searched(leftover_tree, home):
    (home / ".x.1-2.part").write_bytes(b"outside the data folder")
    (leftover_tree / "up").symlink_to(home)
    _files.remove_leftovers(leftover_tree)
    assert (home / ".x.1-2.part").exists()
