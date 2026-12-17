"""Adversarial tests of resumed SFTP downloads, the lock file and the cleanup (#53).

Each test states a property that must hold for any input of its kind: a resumed
file is byte-identical to the server file, a changed server file never yields
mixed bytes, the target never holds a partial file, a contended lock stops with
a clear error, and the cleanup touches only its own files.

The bodies are random, not periodic, so a block written at a wrong offset is
caught.
"""

import contextlib
import errno
import logging
import os
import random
import signal
import subprocess
import sys
import threading
import time
import types
from pathlib import Path, PurePosixPath

import pytest
from conftest import write_config

from plasmasds_utility import (
    DataClient,
    PathError,
    TransferError,
    _config,
    _files,
    _sftp,
)

POSIX = os.name != "nt"
if POSIX:
    import fcntl
    import resource

REMOTE = PurePosixPath("private_html/renate-od/a/x.h5")
KEY = "a/x.h5"
TIMESTAMP = 1519422481
BLOCK = 32768
# Three full blocks and a tail shorter than the 8 kB write buffer of Python, so
# the last write is buffered and only reaches the disk at the flush.
SIZE = 3 * BLOCK + 5000
BODY = random.Random(0).randbytes(SIZE)
CUTS = [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 2 * BLOCK, 2 * BLOCK + 1, SIZE - 1, SIZE]


@pytest.fixture
def sleeps(monkeypatch):
    """Record the backoff waits instead of sleeping."""
    calls = []
    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=calls.append))
    return calls


def server_path(tmp_path):
    return tmp_path / "server" / Path(*REMOTE.parts)


def serve(tmp_path, body, mtime=TIMESTAMP):
    """Put body on the server as REMOTE, with this mtime; return its path."""
    path = server_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))
    return path


def replace_on_server(tmp_path, body, mtime, how):
    """Replace REMOTE with body, in place (same inode) or by a rename."""
    path = server_path(tmp_path)
    if how == "in_place":
        with open(path, "r+b") as file:
            file.write(body)
            file.truncate()
    else:
        fresh = path.with_name("fresh.tmp")
        fresh.write_bytes(body)
        os.replace(fresh, path)
    os.utime(path, (mtime, mtime))


def download(target, **kwargs):
    return _sftp.download(_config.settings(), REMOTE, target, **kwargs)


def hidden(directory):
    """Return the names of the partial and lock files below directory."""
    return sorted(
        p.name for p in directory.rglob(".*") if p.suffix in (".part", ".lock")
    )


def partials(target):
    return sorted(target.parent.glob(f".{target.name}.*.part"))


def read_since(stub, start):
    """Return the offsets and the byte count of REMOTE reads after the first start."""
    reads = stub.reads[str(REMOTE)][start:]
    return [offset for offset, _ in reads], sum(length for _, length in reads)


def assert_prefix_partials(target, limit=SIZE, body=BODY):
    """Every partial of target holds a prefix of body no longer than limit."""
    for path in partials(target):
        data = path.read_bytes()
        assert body.startswith(data), f"{path.name} is not a prefix of the server file"
        assert len(data) <= limit


# --- cut at any offset, then resumed ----------------------------------------


@pytest.mark.parametrize("cut", CUTS)
def test_transfer_cut_at_any_offset_resumes_to_an_identical_file(
    sftp_server, tmp_path, home, sleeps, cut
):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    target.write_bytes(b"previous")
    sftp_server.cut[str(REMOTE)] = cut
    try:
        download(target, attempts=1)
    except TransferError:
        assert target.read_bytes() == b"previous"  # never a partial file
        assert_prefix_partials(target, limit=cut)
    sftp_server.cut.clear()  # a cut at the very end never fires
    kept = sum(p.stat().st_size for p in partials(target))
    start = len(sftp_server.reads[str(REMOTE)])
    download(target)
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == TIMESTAMP
    assert hidden(home) == []
    offsets, count = read_since(sftp_server, start)
    assert all(offset >= kept for offset in offsets)
    assert count == SIZE - kept


@pytest.mark.parametrize("cut", CUTS)
def test_seeded_partial_at_any_offset_resumes_to_an_identical_file(
    sftp_server, tmp_path, home, cut
):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    _files.partial_path(target, SIZE, TIMESTAMP).write_bytes(BODY[:cut])
    download(target)
    assert target.read_bytes() == BODY
    offsets, count = read_since(sftp_server, 0)
    assert all(offset >= cut for offset in offsets)
    assert count == SIZE - cut
    assert hidden(home) == []


def test_large_file_cut_mid_block_resumes_to_an_identical_file(
    sftp_server, tmp_path, home, sleeps
):
    body = random.Random(1).randbytes(3_000_017)
    serve(tmp_path, body)
    target = home / "x.h5"
    sftp_server.cut[str(REMOTE)] = 1_500_001
    with pytest.raises(TransferError):
        download(target, attempts=1)
    assert not target.exists()
    assert_prefix_partials(target, limit=1_500_001, body=body)
    download(target)
    assert target.read_bytes() == body
    assert hidden(home) == []


def test_retried_attempts_after_repeated_cuts_give_an_identical_file(
    sftp_server, tmp_path, home, sleeps
):
    serve(tmp_path, BODY)
    cuts = [BLOCK + 7, 2 * BLOCK + 3]

    def rearm(remote, offset):
        if str(REMOTE) not in sftp_server.cut and cuts:
            sftp_server.cut[str(REMOTE)] = cuts.pop(0)

    sftp_server.cut[str(REMOTE)] = 11
    sftp_server.on_read = rearm
    target = home / "x.h5"
    download(target, attempts=4)
    assert target.read_bytes() == BODY
    assert hidden(home) == []


# --- server file replaced between attempts and between calls -----------------


def _new_body(kind):
    rng = random.Random(kind)
    return {
        "same_size": rng.randbytes(SIZE),
        "larger": rng.randbytes(SIZE + 40000),
        "smaller_than_partial": rng.randbytes(1000),
    }[kind]


@pytest.mark.parametrize("how", ["in_place", "rename"])
@pytest.mark.parametrize("kind", ["same_size", "larger", "smaller_than_partial"])
def test_server_file_replaced_between_attempts_never_mixes(
    sftp_server, tmp_path, home, monkeypatch, kind, how
):
    serve(tmp_path, BODY)
    new = _new_body(kind)
    waits = []

    def swap(seconds):
        waits.append(seconds)
        if len(waits) == 1:
            replace_on_server(tmp_path, new, TIMESTAMP + 100, how)

    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=swap))
    sftp_server.cut[str(REMOTE)] = 2 * BLOCK
    target = home / "x.h5"
    download(target)
    assert target.read_bytes() == new
    assert target.stat().st_mtime == TIMESTAMP + 100
    assert hidden(home) == []


@pytest.mark.parametrize("how", ["in_place", "rename"])
@pytest.mark.parametrize("kind", ["same_size", "larger", "smaller_than_partial"])
def test_server_file_replaced_between_calls_never_mixes(
    sftp_server, tmp_path, home, sleeps, kind, how
):
    serve(tmp_path, BODY)
    new = _new_body(kind)
    sftp_server.cut[str(REMOTE)] = 2 * BLOCK
    target = home / "x.h5"
    with pytest.raises(TransferError):
        download(target, attempts=1)
    replace_on_server(tmp_path, new, TIMESTAMP + 100, how)
    download(target)
    assert target.read_bytes() == new
    assert hidden(home) == []


# The test server reads through a buffered file of 128 kB (Python 3.14), so an
# in-place change reaches the client only past what that buffer holds already.
SERVER_BUFFER = 131072
LONG = random.Random(9).randbytes(4 * SERVER_BUFFER + 777)


def overwrite_midway(stub, tmp_path, new, how):
    """Replace REMOTE with new once the server reads past half of it."""

    def overwrite(remote, offset):
        if offset >= 2 * SERVER_BUFFER and stub.on_read is overwrite:
            stub.on_read = None
            replace_on_server(tmp_path, new, TIMESTAMP + 10, how)

    stub.on_read = overwrite


@pytest.mark.parametrize("how", ["in_place", "rename"])
def test_file_replaced_during_the_transfer_gives_one_whole_version(
    sftp_server, tmp_path, home, sleeps, how
):
    serve(tmp_path, LONG)
    new = random.Random(7).randbytes(len(LONG))
    overwrite_midway(sftp_server, tmp_path, new, how)
    target = home / "x.h5"
    download(target)
    assert target.read_bytes() in (LONG, new)
    assert hidden(home) == []


def test_mixed_partial_is_not_kept_after_a_change_is_detected(
    sftp_server, tmp_path, home, sleeps
):
    # The server file is overwritten in place mid-transfer; the attempt sees the
    # change at its end and fails. The server then gets the old version back
    # with its old mtime (restored from a backup with cp -p, say). The next
    # download must give exactly the old version, not the mixed bytes of the
    # failed attempt.
    serve(tmp_path, LONG)
    new = random.Random(8).randbytes(len(LONG))
    overwrite_midway(sftp_server, tmp_path, new, "in_place")
    target = home / "x.h5"
    with pytest.raises(TransferError, match="changed on the server"):
        download(target, attempts=1)
    replace_on_server(tmp_path, LONG, TIMESTAMP, "in_place")  # restored
    download(target)
    assert target.read_bytes() == LONG


# --- partials of unusual sizes -----------------------------------------------


def test_partial_larger_than_the_server_file_is_discarded(sftp_server, tmp_path, home):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    _files.partial_path(target, SIZE, TIMESTAMP).write_bytes(BODY + b"overflow")
    download(target)
    assert target.read_bytes() == BODY
    assert read_since(sftp_server, 0)[1] == SIZE
    assert hidden(home) == []


def test_full_size_partial_is_finished_without_reading(sftp_server, tmp_path, home):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    _files.partial_path(target, SIZE, TIMESTAMP).write_bytes(BODY)
    download(target)
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == TIMESTAMP
    assert sftp_server.reads[str(REMOTE)] == []
    assert hidden(home) == []


def test_empty_server_file_downloads_to_an_empty_file(sftp_server, tmp_path, home):
    serve(tmp_path, b"")
    target = home / "x.h5"
    target.write_bytes(b"previous")
    download(target)
    assert target.read_bytes() == b""
    assert target.stat().st_mtime == TIMESTAMP
    assert hidden(home) == []


# --- concurrency: threads and processes ---------------------------------------


@pytest.fixture
def two_threads_get(sftp_server, tmp_path, monkeypatch):
    """Run DataClient.get of KEY in two threads that both reach the download."""
    serve(tmp_path, BODY)
    barrier = threading.Barrier(2, timeout=10)
    original = _sftp.download

    def meet(*args, **kwargs):
        barrier.wait()
        return original(*args, **kwargs)

    monkeypatch.setattr(_sftp, "download", meet)
    results = [None, None]

    def run(index):
        try:
            results[index] = DataClient("renate-od").get(KEY)
        except BaseException as error:  # noqa: BLE001  reported below
            results[index] = error

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not any(thread.is_alive() for thread in threads)
    return results


def test_two_threads_never_corrupt_the_target(two_threads_get, home):
    target = DataClient("renate-od").local_path(KEY)
    for result in two_threads_get:
        if isinstance(result, BaseException):
            assert isinstance(result, TransferError), repr(result)
            assert "another process" in str(result)
        else:
            assert result == target
    assert target.read_bytes() == BODY
    assert hidden(target.parent) == []


def test_two_threads_transfer_the_file_once_or_one_is_refused(
    two_threads_get, sftp_server
):
    refused = [r for r in two_threads_get if isinstance(r, BaseException)]
    transferred = read_since(sftp_server, 0)[1]
    assert refused or transferred == SIZE, (
        f"both threads succeeded and {transferred} bytes were read for a "
        f"{SIZE}-byte file"
    )


CHILD = """
import sys
from pathlib import Path, PurePosixPath
from plasmasds_utility import _config, _files, _sftp
sys.stdin.readline()
try:
    _sftp.download(
        _config.settings(), PurePosixPath(sys.argv[1]), Path(sys.argv[2]), attempts=1
    )
except _files.FileInUseError:
    print("in use", flush=True)
except BaseException as error:
    print("error", type(error).__name__, error, flush=True)
else:
    print("ok", flush=True)
"""


def start_child(target):
    return subprocess.Popen(
        [sys.executable, "-c", CHILD, str(REMOTE), str(target)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )


def test_processes_downloading_one_file_give_one_transfer_and_clear_refusals(
    sftp_server, tmp_path, home
):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    children = [start_child(target) for _ in range(3)]
    release = threading.Event()

    def hold(remote, offset):  # the reading process waits for the others
        release.wait(timeout=30)

    sftp_server.on_read = hold
    try:
        for child in children:
            child.stdin.write("go\n")
            child.stdin.flush()
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if sum(child.poll() is not None for child in children) >= 2:
                break
            time.sleep(0.05)
        release.set()
        outcomes = [child.communicate(timeout=60)[0].strip() for child in children]
    finally:
        release.set()
        for child in children:
            with contextlib.suppress(OSError):
                child.kill()
            child.wait()
    assert sorted(outcomes) == ["in use", "in use", "ok"], outcomes
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == TIMESTAMP
    assert hidden(home) == []
    assert read_since(sftp_server, 0)[1] == SIZE


@pytest.fixture
def killed():
    """Released at teardown: the reads of a killed child stay held until then.

    So reads it had queued are not served, and counted, during the next
    download.
    """
    event = threading.Event()
    yield event
    event.set()


def kill_mid_transfer(stub, target, body, hold_from, wait, killed):
    """Start a child download, kill it once it has written, return the partial.

    The server holds every read from hold_from on, so the child has received
    the bytes before it and waits for the rest when it is killed.
    """

    def hold(remote, offset):
        if offset >= hold_from:
            killed.wait(timeout=60)

    stub.on_read = hold
    child = start_child(target)
    partial = _files.partial_path(target, len(body), TIMESTAMP)
    try:
        child.stdin.write("go\n")
        child.stdin.flush()
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if partial.exists() and partial.stat().st_size > 0:
                break
            time.sleep(0.02)
    finally:
        child.kill()
        child.wait(timeout=30)
    stub.on_read = None
    return partial


def test_process_killed_mid_transfer_keeps_the_blocks_it_received(
    sftp_server, tmp_path, home, killed
):
    # Two blocks have reached the child, which then waits 10 s for the third
    # before it is killed (a job killed at its time limit, say). What it
    # received must be on disk.
    serve(tmp_path, BODY)
    target = home / "x.h5"
    partial = kill_mid_transfer(
        sftp_server, target, BODY, 2 * BLOCK, wait=10, killed=killed
    )
    served = sum(length for _, length in sftp_server.reads[str(REMOTE)])
    assert served == 2 * BLOCK
    kept = partial.read_bytes() if partial.exists() else b""
    assert BODY.startswith(kept)
    assert kept, f"{served} bytes reached the child, none of them are on disk"


def test_process_killed_mid_transfer_leaves_a_partial_the_next_download_resumes(
    sftp_server, tmp_path, home, killed
):
    body = random.Random(3).randbytes(1_000_003)
    serve(tmp_path, body)
    target = home / "x.h5"
    partial = kill_mid_transfer(
        sftp_server, target, body, 700_000, wait=30, killed=killed
    )
    assert not target.exists()
    kept = partial.read_bytes()
    assert kept and body.startswith(kept)
    start = len(sftp_server.reads[str(REMOTE)])
    download(target)
    assert target.read_bytes() == body
    # Only where reads start: the killed child's queued reads may still be
    # served and logged after `start` (seen on Windows CI).
    offsets, _ = read_since(sftp_server, start)
    assert all(offset >= len(kept) for offset in offsets)
    assert hidden(home) == []


# --- the lock-after-unlink race -----------------------------------------------


def _hold(path):
    """Take the lock file the way another process would: return its fd."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return fd


def _contended(path):
    """Return whether a fresh open and lock of path is refused."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


@pytest.mark.skipif(not POSIX, reason="flock")
def test_lock_taken_on_a_lock_file_its_holder_just_removed_is_retaken(
    home, monkeypatch
):
    # The waiter opens the lock file, then the holder removes it and unlocks,
    # then the waiter locks the removed file. It must not believe it holds the
    # lock: it locks the file now at the path, which others then see as taken.
    target = home / "x.h5"
    path = _files.lock_path(target)
    holder = _hold(path)
    real = _files._try_lock
    calls = []

    def race(fd):
        calls.append(fd)
        if len(calls) == 1:
            os.unlink(path)
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)
        real(fd)

    monkeypatch.setattr(_files, "_try_lock", race)
    with _files.locked(target):
        assert len(calls) >= 2  # retried on the file at the path
        assert path.exists()
        assert _contended(path)
    assert not path.exists()


@pytest.mark.skipif(not POSIX, reason="flock")
def test_lock_file_replaced_and_taken_by_a_third_process_is_contended(
    home, monkeypatch
):
    target = home / "x.h5"
    path = _files.lock_path(target)
    holder = _hold(path)
    third = []
    real = _files._try_lock

    def race(fd):
        if not third:
            os.unlink(path)
            fcntl.flock(holder, fcntl.LOCK_UN)
            os.close(holder)
            third.append(_hold(path))  # a new lock file, taken by someone else
        real(fd)

    monkeypatch.setattr(_files, "_try_lock", race)
    try:
        with pytest.raises(_files.FileInUseError, match="another process"):
            with _files.locked(target):
                pass
        assert path.exists()  # the third process's lock file is left alone
    finally:
        os.close(third[0])


def test_partial_moved_into_place_between_measuring_and_opening_is_not_zero_filled(
    sftp_server, tmp_path, home, monkeypatch
):
    # Where the lock silently does nothing (Lustre, GPFS, some NFS), another
    # writer of the same server version may finish and rename the partial file
    # after this process measured it but before it opened it. The README says
    # the result is then still correct.
    serve(tmp_path, BODY)
    target = home / "x.h5"
    partial = _files.partial_path(target, SIZE, TIMESTAMP)
    partial.write_bytes(BODY[:BLOCK])
    monkeypatch.setattr(_files, "_try_lock", lambda fd: None)  # a no-op lock
    real_open = _files._open_at

    def other_writer_finishes(path):
        if path == partial and partial.exists():
            with open(partial, "r+b") as file:
                file.seek(BLOCK)
                file.write(BODY[BLOCK:])
            os.utime(partial, (TIMESTAMP, TIMESTAMP))
            os.replace(partial, target)
        return real_open(path)

    monkeypatch.setattr(_files, "_open_at", other_writer_finishes)
    with contextlib.suppress(PathError):
        download(target)
    assert target.read_bytes() == BODY


# --- interruptions and local failures -----------------------------------------


def test_ctrl_c_in_get_keeps_the_partial_and_the_next_get_resumes(
    sftp_server, tmp_path, home, monkeypatch
):
    serve(tmp_path, BODY)
    progress = _config.progress

    def interrupt_late(verb, name, total, done=0):
        def callback(received, total=None):
            if received >= 2 * BLOCK:
                raise KeyboardInterrupt

        return callback

    monkeypatch.setattr(_config, "progress", interrupt_late)
    data = DataClient("renate-od")
    target = data.local_path(KEY)
    with pytest.raises(KeyboardInterrupt):
        data.get(KEY)
    assert not target.exists()
    assert not _files.lock_path(target).exists()
    assert _files._held == set()
    (partial,) = partials(target)
    kept = partial.read_bytes()
    assert kept and BODY.startswith(kept)
    monkeypatch.setattr(_config, "progress", progress)
    start = len(sftp_server.reads[str(REMOTE)])
    assert data.get(KEY) == target
    assert target.read_bytes() == BODY
    offsets, count = read_since(sftp_server, start)
    assert all(offset >= len(kept) for offset in offsets)
    assert count == SIZE - len(kept)


@pytest.fixture
def file_size_limit():
    """Set a soft limit on the size of files this process writes (a full disk)."""
    soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    handler = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)

    def limit(size):
        resource.setrlimit(resource.RLIMIT_FSIZE, (size, hard))

    yield limit
    resource.setrlimit(resource.RLIMIT_FSIZE, (soft, hard))
    signal.signal(signal.SIGXFSZ, handler)


@pytest.mark.skipif(not POSIX, reason="RLIMIT_FSIZE")
@pytest.mark.parametrize(
    "limit",
    [BLOCK + 5000, 2 * BLOCK, SIZE - 100],
    ids=["mid_block", "boundary", "tail"],
)
def test_full_disk_is_a_path_error_that_keeps_the_partial(
    sftp_server, tmp_path, home, sleeps, file_size_limit, limit
):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    target.write_bytes(b"previous")
    file_size_limit(limit)
    try:
        with pytest.raises(PathError):
            download(target)
    finally:
        file_size_limit(2**62)
    assert sftp_server.connections == 1  # not retried
    assert sleeps == []
    assert target.read_bytes() == b"previous"
    assert_prefix_partials(target, limit=limit)
    download(target)
    assert target.read_bytes() == BODY


@pytest.mark.parametrize("attempts", [1, 2, 5])
def test_retries_stay_bounded_by_the_attempts(
    sftp_server, tmp_path, home, sleeps, attempts
):
    serve(tmp_path, BODY)
    sftp_server.extra_size[str(REMOTE)] = 10  # every transfer looks truncated
    target = home / "x.h5"
    with pytest.raises(TransferError, match=f"after {attempts} attempt"):
        download(target, attempts=attempts)
    assert sftp_server.opens[str(REMOTE)] == attempts
    assert sftp_server.connections == attempts
    assert len(sleeps) == attempts - 1
    assert not target.exists()


def test_error_names_a_kept_partial_only_if_the_next_download_continues_it(
    sftp_server, tmp_path, home, sleeps
):
    # A partial of an older server version is on disk, and every attempt fails
    # before the server file is opened. If the message promises that the next
    # download continues a partial, the next download must read from its end.
    serve(tmp_path, BODY)
    target = home / "x.h5"
    stale = _files.partial_path(target, SIZE, TIMESTAMP - 100)
    stale.write_bytes(BODY[:BLOCK])
    sftp_server.fail_connections = 3
    with pytest.raises(TransferError) as error:
        download(target)
    promised = "next download of this file continues it" in str(error.value)
    download(target)
    assert target.read_bytes() == BODY
    if promised:
        offsets, _ = read_since(sftp_server, 0)
        assert min(offsets) >= BLOCK, (
            f"the error said {stale.name} is continued, but the next download "
            "read the file from the start"
        )


@pytest.mark.skipif(not POSIX, reason="NAME_MAX of 255 bytes")
def test_long_file_name_that_the_old_temporary_name_allowed_still_downloads(
    sftp_server, tmp_path, home
):
    # The old temporary name was ".<name>.<8 hex>.part", 15 bytes longer than
    # the name. A name that fitted then must still download.
    name = "n" * (255 - len("..12345678.part"))
    remote = REMOTE.parent / name
    path = tmp_path / "server" / Path(*remote.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(BODY)
    target = home / name
    _sftp.download(_config.settings(), remote, target)
    assert target.read_bytes() == BODY


# --- contention as the client sees it ----------------------------------------


def test_contended_private_download_does_not_fall_back_to_public_data(
    sftp_server, http_server, tmp_path, other_process
):
    serve(tmp_path, BODY)
    http_server.serve("/~data/renate-od/a/x.h5", {"body": b"public copy"})
    settings = _config.settings()
    write_config(
        host="127.0.0.1",
        port=sftp_server.port,
        host_keys=settings["host_keys"],
        ssh_key=settings["ssh_key"],
        public_url=http_server.url("/~data"),
    )
    data = DataClient("renate-od")
    target = data.local_path(KEY)
    target.parent.mkdir(parents=True)
    assert other_process(target) is not None
    with pytest.raises(TransferError, match="another process"):
        data.get(KEY)
    assert not data.local_path(KEY, private=False).exists()
    assert http_server.requests == {}


# --- remove_partial_files ---------------------------------------------------


def _client_dir():
    data = DataClient("renate-od")
    folder = data.local_path(KEY).parent
    folder.mkdir(parents=True, exist_ok=True)
    return data, folder


def test_cleanup_skips_a_target_locked_by_another_process(home, other_process):
    data, folder = _client_dir()
    busy = folder / "busy.h5"
    busy_partial = _files.partial_path(busy, 10, 5)
    busy_partial.write_bytes(b"12345")
    idle_partial = _files.partial_path(folder / "idle.h5", 10, 5)
    idle_partial.write_bytes(b"12345")
    assert other_process(busy) is not None
    removed = data.remove_partial_files()
    assert busy_partial.exists()
    assert _files.lock_path(busy).exists()
    assert not idle_partial.exists()
    assert idle_partial in removed
    assert busy_partial not in removed


USER_FILES = [
    "x.h5",
    ".x.part.bak",
    "x.part",
    "x.h5.10-5.part",
    ".x.h5.part",
    ".x.h5.10-5.part.txt",
    ".x.h5.abc-5.part",
    ".x.h5.10-.part",
    ".x.h5.-5.part",
    ".x.h5.10_5.part",
    "notes.lock",
    ".x.h5.lock.bak",
]


def test_cleanup_never_removes_files_that_are_not_its_own(home):
    data, folder = _client_dir()
    for name in USER_FILES:
        (folder / name).write_bytes(b"user data")
    (folder / ".dir.h5.10-5.part").mkdir()
    link = folder / ".link.h5.10-5.part"
    link.symlink_to(folder / "x.h5")
    ours = _files.partial_path(folder / "x.h5", 10, 5)
    ours.write_bytes(b"12345")
    removed = data.remove_partial_files()
    assert removed == [ours]
    for name in USER_FILES:
        assert (folder / name).read_bytes() == b"user data", name
    assert (folder / ".dir.h5.10-5.part").is_dir()
    assert link.is_symlink()


def test_cleanup_never_removes_a_non_empty_file_named_like_a_lock_file(home):
    # A non-empty ".<name>.lock" is not a lock file of the utility, which
    # writes nothing to it; the cleanup must leave it even next to a partial.
    data, folder = _client_dir()
    user = folder / ".x.h5.lock"
    user.write_bytes(b"someone else's lock with content")
    ours = _files.partial_path(folder / "x.h5", 10, 5)
    ours.write_bytes(b"12345")
    removed = data.remove_partial_files()
    assert ours in removed
    assert user not in removed
    assert user.exists(), "the cleanup removed a non-empty user file"


def test_cleanup_in_the_middle_of_a_download_leaves_its_partial(
    sftp_server, tmp_path, home
):
    serve(tmp_path, BODY)
    data = DataClient("renate-od")
    target = data.local_path(KEY)
    found = []

    def clean(remote, offset):
        if offset >= 2 * BLOCK and not found:
            found.append(data.remove_partial_files())

    sftp_server.on_read = clean
    assert data.get(KEY) == target
    assert target.read_bytes() == BODY
    assert found == [[]]
    assert hidden(target.parent) == []


def test_cleanup_of_a_missing_client_directory_finds_nothing(home):
    assert DataClient("renate-od").remove_partial_files() == []


# --- check_updates and progress -----------------------------------------------


def test_check_updates_never_counts_partial_or_lock_files(
    sftp_server, tmp_path, home, capsys, caplog
):
    serve(tmp_path, BODY, mtime=TIMESTAMP + 100)
    data = DataClient("renate-od")
    target = data.local_path(KEY)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"old")
    os.utime(target, (TIMESTAMP, TIMESTAMP))
    _files.partial_path(target, SIZE, TIMESTAMP + 100).write_bytes(BODY[:BLOCK])
    _files.lock_path(target).write_bytes(b"")
    _files.partial_path(target.parent / "y.h5", 3, 4).write_bytes(b"ab")
    _files.lock_path(target.parent / "y.h5").write_bytes(b"")
    caplog.set_level(logging.WARNING, logger="plasmasds_utility")
    assert data.check_updates() == [target]
    assert "1 local file(s) of renate-od: 1 updated" in capsys.readouterr().err
    assert not any(
        "part" in r.getMessage() or "lock" in r.getMessage() for r in caplog.records
    )
    assert target.read_bytes() == BODY
    offsets, count = read_since(sftp_server, 0)
    assert min(offsets) >= BLOCK and count == SIZE - BLOCK


def test_progress_counts_the_resumed_offset(sftp_server, tmp_path, home, monkeypatch):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    offset = BLOCK + 123
    _files.partial_path(target, SIZE, TIMESTAMP).write_bytes(BODY[:offset])
    starts, reports = [], []

    def spy(verb, name, total, done=0):
        starts.append((total, done))
        return lambda count, total=None: reports.append(count)

    monkeypatch.setattr(_config, "progress", spy)
    download(target)
    assert starts == [(SIZE, offset)]
    assert reports == sorted(reports)
    assert all(count > offset for count in reports)
    assert reports[-1] == SIZE


def test_progress_lines_of_a_resumed_download_start_at_its_offset(
    sftp_server, tmp_path, home, monkeypatch, capsys, caplog
):
    monkeypatch.setattr(_config, "_PROGRESS_SIZE", 1)
    body = random.Random(2).randbytes(3_000_000)
    serve(tmp_path, body)
    target = home / "x.h5"
    _files.partial_path(target, len(body), TIMESTAMP).write_bytes(body[:1_650_000])
    caplog.set_level(logging.INFO, logger="plasmasds_utility")
    download(target)
    assert target.read_bytes() == body
    assert "(3 MB), resuming from 1 MB" in capsys.readouterr().err
    tenths = [
        int(r.getMessage().split(": ")[1].split(" %")[0])
        for r in caplog.records
        if f"downloading {REMOTE}: " in r.getMessage() and " % (" in r.getMessage()
    ]
    assert tenths == [60, 70, 80, 90, 100]


def test_lock_refusal_is_not_an_os_error():
    assert not issubclass(_files.FileInUseError, OSError)
    assert errno.EAGAIN in _files._CONTENDED or not POSIX
