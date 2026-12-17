"""Resumed SFTP uploads through the staging folder.

The properties checked: for any point at which a transfer stops, the file that
ends up on the server is byte-identical to the local file; data already staged
is not sent again; a staged file that does not match the local file is never
continued, so no mix of two versions reaches the server; and the target name
never holds a partial file.
"""

import logging
import os
import types
from pathlib import PurePosixPath

import paramiko
import pytest

from plasmasds_utility import (
    PathError,
    TransferError,
    _config,
    _paths,
    _sftp,
    client,
)

BLOCK = _sftp._BLOCK
SIZE = 3 * BLOCK + 17
REMOTE = PurePosixPath("private_html/renate-od/a/x.h5")
ARCHIVE = PurePosixPath("private_html/renate-od/archive/a/x.h5")
CUTS = [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1]
OFFSETS = [*CUTS, SIZE]


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Record the backoff waits instead of sleeping."""
    calls = []
    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=calls.append))
    return calls


@pytest.fixture
def server(sftp_server, tmp_path):
    """The test server, and a function giving the local path of a server path."""
    root = tmp_path / "server"
    return sftp_server, lambda remote: root.joinpath(*PurePosixPath(remote).parts)


@pytest.fixture
def source(tmp_path):
    path = tmp_path / "local" / "x.h5"
    path.parent.mkdir()
    path.write_bytes(os.urandom(SIZE))
    return path


def upload(source, **kwargs):
    return _sftp.upload(_config.settings(), source, REMOTE, **kwargs)


def staged_of(source):
    status = source.stat()
    return _paths.staged_path(
        _config.settings(), REMOTE, status.st_size, status.st_mtime_ns
    )


def stage(server, source, content):
    """Put content on the server as the staged file of source."""
    stub, local = server
    path = local(staged_of(source))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def written_below(stub, path, offset):
    """Return the writes to path that started below offset."""
    return [w for w in stub.writes[str(path)] if w[0] < offset]


def target_is_never_partial(server, old=None):
    """Check at every write that the target is absent or holds old."""
    stub, local = server
    seen = []

    def check(path, offset):
        target = local(REMOTE)
        seen.append(target.read_bytes() if target.exists() else None)

    stub.on_write = check
    return lambda: all(content == old for content in seen) and seen


@pytest.mark.parametrize("cut", CUTS)
def test_upload_cut_at_any_byte_resumes_to_an_identical_file(server, source, cut):
    stub, local = server
    staged = staged_of(source)
    stub.write_cut[str(staged)] = cut
    with pytest.raises(TransferError, match="continues it"):
        upload(source, attempts=1)
    assert local(staged).read_bytes() == source.read_bytes()[:cut]
    assert not local(REMOTE).exists()
    stub.writes.clear()
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert written_below(stub, staged, cut) == []
    assert not local(staged).exists()


@pytest.mark.parametrize("cut", CUTS)
def test_upload_cut_resumes_within_one_call(server, source, cut, sleeps):
    stub, local = server
    stub.write_cut[str(staged_of(source))] = cut
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert len(sleeps) == 1


@pytest.mark.parametrize("offset", OFFSETS)
def test_staged_start_of_the_file_is_continued_from_its_end(server, source, offset):
    stub, local = server
    stage(server, source, source.read_bytes()[:offset])
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert written_below(stub, staged_of(source), offset) == []
    written = sum(length for _, length in stub.writes[str(staged_of(source))])
    assert written == SIZE - offset


@pytest.mark.parametrize("offset", [1, BLOCK, SIZE - 1, SIZE])
def test_staged_file_with_another_end_is_written_anew(server, source, offset):
    stub, local = server
    content = bytearray(source.read_bytes()[:offset])
    content[-1] ^= 0xFF  # differs in its last byte
    stage(server, source, bytes(content))
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert stub.writes[str(staged_of(source))][0][0] == 0


@pytest.mark.parametrize("gap", [1, BLOCK, SIZE // 2])
def test_staged_file_ending_in_a_gap_is_written_anew(server, source, gap):
    # A failed pipelined write can leave zeros before data that did arrive.
    stub, local = server
    stage(server, source, source.read_bytes()[: SIZE - 1 - gap] + bytes(gap))
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()


def test_staged_file_larger_than_the_local_file_is_written_anew(server, source):
    stub, local = server
    stage(server, source, source.read_bytes() + b"more")
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert stub.writes[str(staged_of(source))][0][0] == 0


@pytest.mark.parametrize("blocks", [4, 102])  # pipelined answers: read at the end
@pytest.mark.parametrize("where", ["first", "middle", "last"])
def test_write_error_removes_the_staged_file(server, tmp_path, blocks, where):
    stub, local = server
    source = tmp_path / "x.h5"
    source.write_bytes(os.urandom(blocks * BLOCK - 5))
    size = source.stat().st_size
    offset = {"first": 0, "middle": size // 2, "last": size - 1}[where]
    stub.write_fail[str(staged_of(source))] = offset  # later writes succeed: a gap
    with pytest.raises(TransferError):
        upload(source, attempts=1)
    assert not local(staged_of(source)).exists()
    assert not local(REMOTE).exists()
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()


def test_changed_local_file_does_not_continue_the_old_staged_file(server, source):
    stub, local = server
    old = staged_of(source)
    stub.write_cut[str(old)] = SIZE // 2
    with pytest.raises(TransferError):
        upload(source, attempts=1)
    source.write_bytes(os.urandom(SIZE))  # same size, new content and mtime
    os.utime(source, ns=(1, old_mtime_ns(old) + 1))
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert not local(old).exists()  # stale: removed


def old_mtime_ns(staged):
    return int(staged.name.rsplit("-", 1)[1].removesuffix(".part"))


def test_stale_removal_leaves_other_files_alone(server, source):
    stub, local = server
    folder = local(staged_of(source)).parent
    folder.mkdir(parents=True)
    others = [
        ".y.h5.1-2.part",  # another key
        ".x.h5.1-2.lock",
        "x.h5.1-2.part",
        ".x.h5.abc.part",
        ".x.h5.part",
        "notes.txt",
    ]
    for name in others:
        (folder / name).write_bytes(b"keep")
    (folder / ".x.h5.1-2.part").write_bytes(b"stale")
    upload(source)
    assert sorted(p.name for p in folder.iterdir()) == sorted(others)


def test_target_never_holds_a_partial_file(server, source):
    stub, local = server
    stub.write_cut[str(staged_of(source))] = BLOCK + 1
    never_partial = target_is_never_partial(server)
    upload(source)
    assert never_partial()
    assert local(REMOTE).read_bytes() == source.read_bytes()


def test_replaced_target_holds_the_old_file_until_the_rename(server, source):
    stub, local = server
    local(REMOTE).parent.mkdir(parents=True)
    local(REMOTE).write_bytes(b"old data")
    stub.write_cut[str(staged_of(source))] = BLOCK + 1
    never_partial = target_is_never_partial(server, old=b"old data")
    upload(source, archive_to=ARCHIVE)
    assert never_partial()
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert local(ARCHIVE).read_bytes() == b"old data"


def test_no_partial_file_is_ever_in_the_target_tree(server, source):
    stub, local = server
    stub.write_cut[str(staged_of(source))] = BLOCK
    seen = []
    stub.on_write = lambda path, offset: seen.extend(
        local("private_html").rglob("*.part")
    )
    with pytest.raises(TransferError):
        upload(source, attempts=1)
    upload(source)
    assert seen == []
    assert list(local("private_html").rglob("*.part")) == []


def test_removed_staged_file_is_not_taken_for_a_done_rename(
    server, source, monkeypatch
):
    # The staged name is predictable: another upload or a cleanup may remove it.
    stub, local = server

    def remove_then_fail(sftp, old, new):
        local(old).unlink()
        raise OSError("Failure")

    monkeypatch.setattr(paramiko.SFTPClient, "rename", remove_then_fail)
    with pytest.raises(TransferError, match="not known whether .* was created"):
        upload(source)
    assert not local(REMOTE).exists()


def test_staged_file_name_too_long_is_refused_before_sending(server, tmp_path):
    stub, local = server
    source = tmp_path / ("x" * 230)
    source.write_bytes(b"data")
    remote = REMOTE.parent / source.name
    with pytest.raises(PathError, match="longer than 255 bytes"):
        _sftp.upload(_config.settings(), source, remote)
    assert stub.operations["write"] == 0


def test_resumed_upload_reports_progress_from_its_offset(
    server, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.INFO, logger="plasmasds_utility")
    monkeypatch.setattr(_config, "_PROGRESS_SIZE", 1)
    source = tmp_path / "x.h5"
    source.write_bytes(os.urandom(3_000_000))
    stage(server, source, source.read_bytes()[:2_000_000])
    upload(source)
    messages = [r.getMessage() for r in caplog.records]
    assert any("resuming from 2 MB" in m for m in messages)
    assert f"uploading {REMOTE}: 60 % (1 of 3 MB)" not in messages
    assert f"uploading {REMOTE}: 100 % (3 of 3 MB)" in messages


TAIL_BLOCKS = 1024 * 1024 // BLOCK  # the owner's tail: the last MiB is compared


@pytest.mark.parametrize(
    "distance", [1, TAIL_BLOCKS - 1, TAIL_BLOCKS, TAIL_BLOCKS + 1, 101, 150]
)
@pytest.mark.parametrize("stop", ["cut", "interrupt", "local read error"])
def test_write_error_then_a_stop_never_completes_a_gap(
    server, tmp_path, monkeypatch, distance, stop
):
    # A pipelined write fails, and the upload stops some blocks later, before
    # it would otherwise read that answer. Whatever the distance, the key ends
    # up identical to the local file, or the upload fails.
    stub, local = server
    source = tmp_path / "x.h5"
    source.write_bytes(os.urandom(200 * BLOCK).replace(b"\0", b"\1"))
    staged = staged_of(source)
    failing, stopping = 10 * BLOCK, (10 + distance) * BLOCK
    stub.write_fail[str(staged)] = failing
    with pytest.MonkeyPatch.context() as patch:
        if stop == "cut":
            stub.write_cut[str(staged)] = stopping
            expected = TransferError
        else:
            expected = KeyboardInterrupt if stop == "interrupt" else PathError
            real = _config.progress

            def progress(verb, name, total, done=0):
                callback = real(verb, name, total, done=done)

                def report(value, total=None):
                    if value >= stopping:
                        raise expected("stopped")
                    return callback(value, total)

                return report

            patch.setattr(_config, "progress", progress)
        with pytest.raises((expected, TransferError)):
            upload(source, attempts=1)
    stub.write_cut.clear()
    stub.write_fail.clear()
    try:
        upload(source)
    except TransferError:
        assert not local(REMOTE).exists()
        return
    assert local(REMOTE).read_bytes() == source.read_bytes()


OLD = 1_500_000_000


@pytest.mark.parametrize("staged", ["none", "half", "all"])
@pytest.mark.parametrize("key_mtime", [OLD, 4_000_000_000])  # past, future
def test_replacement_is_newer_than_the_file_it_replaces(
    server, source, staged, key_mtime
):
    # A staged file finished in an earlier call keeps the time of its last
    # write; users of the old file must still see the new one as newer.
    stub, local = server
    data = source.read_bytes()
    if staged != "none":
        path = stage(server, source, data if staged == "all" else data[: SIZE // 2])
        os.utime(path, (OLD - 100, OLD - 100))
    key = local(REMOTE)
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_bytes(b"old data")
    os.utime(key, (key_mtime, key_mtime))
    mtime = upload(source, archive_to=ARCHIVE)
    assert key.read_bytes() == data
    assert mtime == int(key.stat().st_mtime)
    # A user's copy of the old file: get(update="if_newer") must fetch the new one.
    copy = source.parent / "copy_of_old"
    copy.write_bytes(b"old data")
    os.utime(copy, (key_mtime, key_mtime))
    assert client._newer(copy, len(data), mtime)


@pytest.mark.parametrize(
    "writes", [TAIL_BLOCKS + 10, TAIL_BLOCKS + 11, TAIL_BLOCKS + 12]
)
def test_interrupt_while_waiting_for_a_write_answer_never_completes_a_gap(
    server, tmp_path, monkeypatch, writes
):
    # Write 11 (block 10) fails; Ctrl-C comes while the upload waits for an
    # answer, after the given number of writes, when the server may have done
    # all of them.
    stub, local = server
    source = tmp_path / "x.h5"
    source.write_bytes(os.urandom(200 * BLOCK).replace(b"\0", b"\1"))
    staged = staged_of(source)
    stub.write_fail[str(staged)] = 10 * BLOCK
    count = {"writes": 0, "armed": True}
    real_write = paramiko.SFTPFile._write
    real_read = paramiko.SFTPClient._read_response

    def write(file, data):
        count["writes"] += 1
        return real_write(file, data)

    def read_response(sftp, waitfor=None):
        if count["armed"] and count["writes"] >= writes:
            count["armed"] = False
            raise KeyboardInterrupt
        return real_read(sftp, waitfor)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(paramiko.SFTPFile, "_write", write)
        patch.setattr(paramiko.SFTPClient, "_read_response", read_response)
        with pytest.raises((KeyboardInterrupt, TransferError)):
            upload(source, attempts=1)
    stub.write_fail.clear()
    try:
        upload(source)
    except TransferError:
        assert not local(REMOTE).exists()
        return
    assert local(REMOTE).read_bytes() == source.read_bytes()


@pytest.mark.skipif(os.name == "nt", reason="Windows cannot remove an open file")
def test_staged_file_removed_during_the_upload_is_sent_again(server, source):
    # Its name is predictable, so another upload's stale removal or a cleanup
    # may remove it mid-upload. The upload must not blame the key, must not
    # remember the key as missing, and must end with the local file at the key.
    stub, local = server
    staged = staged_of(source)
    removed = []

    def remove_once(remote, offset):
        if remote == str(staged) and offset > 0 and not removed:
            local(staged).unlink()
            removed.append(offset)

    stub.on_write = remove_once
    upload(source)
    assert removed
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert not local(staged).exists()
