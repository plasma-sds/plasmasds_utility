"""Adversarial tests of resumed SFTP uploads through the staging folder.

Properties checked, independent of how the upload is built:

- whatever byte a transfer stops at, and however it stops (a lost connection,
  Ctrl-C, a write error), the file that ends up at the key is byte-identical to
  the local file, or the upload fails;
- the key holds nothing, or the old file, until the final rename;
- a staged file that is not a start of the local file is never completed;
- the #16 rules hold across attempts, also when files appear between them;
- staged paths of different keys, trees and clients never collide, and no key
  leads out of the staging folder;
- the server cleanup removes only old staged files of the client.
"""

import json
import os
import types
from pathlib import PurePosixPath

import paramiko
import pytest

from plasmasds_utility import (
    AlreadyOnServerError,
    AuthError,
    ConfigError,
    DataClient,
    PathError,
    TransferError,
    _config,
    _paths,
    _sftp,
)

BLOCK = _sftp._BLOCK
TAIL = 1024 * 1024  # the owner's tail length: the last MiB is compared
SIZE = 3 * BLOCK + 17
REMOTE = PurePosixPath("private_html/renate-od/a/x.h5")
ARCHIVE = PurePosixPath("private_html/renate-od/archive/a/x.h5")
CUTS = [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, 2 * BLOCK, SIZE - 1, SIZE]
HOUR = 3600
OLD = 1_500_000_000


class _Sleeps(list):
    """The waits, and functions to run at the next wait (between attempts)."""

    def __init__(self):
        super().__init__()
        self.between_attempts = []


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    """Record the backoff waits instead of sleeping; run hooks set in between."""
    calls = _Sleeps()
    hooks = calls.between_attempts

    def sleep(seconds):
        calls.append(seconds)
        while hooks:
            hooks.pop(0)()

    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=sleep))
    return calls


@pytest.fixture
def server(sftp_server, tmp_path):
    """The test server, and a function giving the local path of a server path."""
    root = tmp_path / "server"
    return sftp_server, lambda remote: root.joinpath(*PurePosixPath(remote).parts)


def make_source(tmp_path, size=SIZE, name="x.h5"):
    path = tmp_path / "local" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(os.urandom(size))
    return path


@pytest.fixture
def source(tmp_path):
    return make_source(tmp_path)


def upload(source, remote=REMOTE, **kwargs):
    return _sftp.upload(_config.settings(), source, remote, **kwargs)


def staged_of(source, remote=REMOTE):
    status = source.stat()
    return _paths.staged_path(
        _config.settings(), remote, status.st_size, status.st_mtime_ns
    )


def put(local, remote, content):
    path = local(remote)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def watch_key(server, remote=REMOTE):
    """Record what the key holds at every write to the server."""
    stub, local = server
    seen = []

    def check(path, offset):
        target = local(remote)
        seen.append(target.read_bytes() if target.exists() else None)

    stub.on_write = check
    return seen


def update_config(**settings):
    path = _config.config_dir() / _config.CONFIG_FILE
    current = json.loads(path.read_text(encoding="utf-8"))
    current.update(settings)
    path.write_text(json.dumps(current), encoding="utf-8")
    _config._settings = None


# Cut at many offsets, resumed in the next call and in the next attempt.


@pytest.mark.parametrize("cut", CUTS)
@pytest.mark.parametrize("within_call", [False, True])
def test_cut_upload_resumes_to_an_identical_file(server, source, cut, within_call):
    stub, local = server
    staged = staged_of(source)
    stub.write_cut[str(staged)] = cut
    seen = watch_key(server)
    done = False
    if not within_call:
        try:
            upload(source, attempts=1)
            done = True  # a cut at SIZE comes after the last write
        except TransferError:
            assert local(staged).read_bytes() == source.read_bytes()[:cut]
            assert not local(REMOTE).exists()
    if not done:
        upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert all(content is None for content in seen)
    assert not local(staged).exists()
    for offset, length in stub.writes[str(staged)]:
        assert offset + length <= SIZE


@pytest.mark.parametrize("cut", [0, 1, BLOCK, 2 * BLOCK + 5, SIZE - 1])
def test_cut_replacement_keeps_the_old_file_at_the_key_until_the_end(
    server, source, cut
):
    stub, local = server
    put(local, REMOTE, b"old data")
    stub.write_cut[str(staged_of(source))] = cut
    seen = watch_key(server)
    with pytest.raises(TransferError, match="continues it"):
        upload(source, archive_to=ARCHIVE, attempts=1)
    assert local(REMOTE).read_bytes() == b"old data"
    upload(source, archive_to=ARCHIVE)
    assert all(content == b"old data" for content in seen)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert local(ARCHIVE).read_bytes() == b"old data"


def test_empty_local_file_uploads_and_resumes(server, tmp_path):
    stub, local = server
    source = make_source(tmp_path, size=0)
    put(local, staged_of(source), b"")
    upload(source)
    assert local(REMOTE).read_bytes() == b""
    assert not local(staged_of(source)).exists()


# Gaps and mismatched staged files.


@pytest.mark.parametrize("within_call", [False, True])
def test_write_error_then_lost_connection_never_completes_a_gap(
    server, tmp_path, within_call
):
    # One pipelined write fails (a full disk for a moment), and the connection
    # drops before its answer is read: the staged file keeps a gap of zeros far
    # behind its end. The resumed upload must not complete it.
    stub, local = server
    source = make_source(tmp_path, size=100 * BLOCK)
    staged = staged_of(source)
    stub.write_fail[str(staged)] = 10 * BLOCK
    stub.write_cut[str(staged)] = 60 * BLOCK
    if not within_call:
        with pytest.raises(TransferError):
            upload(source, attempts=1)
    try:
        upload(source)
    except TransferError:
        return  # a failure is acceptable; a corrupt file at the key is not
    data, expected = local(REMOTE).read_bytes(), source.read_bytes()
    wrong = [i for i, (a, b) in enumerate(zip(data, expected, strict=True)) if a != b]
    assert data == expected, (
        f"corrupt upload: {len(wrong)} bytes differ, from offset {wrong[0]}"
    )


def test_ctrl_c_after_a_write_error_never_completes_a_gap(server, tmp_path):
    stub, local = server
    source = make_source(tmp_path, size=100 * BLOCK)
    staged = staged_of(source)
    stub.write_fail[str(staged)] = 10 * BLOCK
    with pytest.MonkeyPatch.context() as patch, pytest.raises(KeyboardInterrupt):
        interrupt_at(patch, 60 * BLOCK)
        upload(source)
    try:
        upload(source)
    except TransferError:
        return
    assert local(REMOTE).read_bytes() == source.read_bytes()


@pytest.mark.parametrize(
    "gap_end",
    [1, BLOCK, TAIL - 1],
    ids=lambda n: f"gap_ends_{n}_before_end",
)
def test_staged_file_with_a_gap_in_the_tail_is_never_completed(
    server, tmp_path, gap_end
):
    # A gap of zeros a failed pipelined write leaves in the compared tail. The
    # owner's rule compares only the last MiB; a gap further back cannot come
    # from the upload, which leaves at most a tail of writes unanswered (see
    # test_write_error_then_a_stop_never_completes_a_gap).
    stub, local = server
    source = make_source(tmp_path, size=3 * TAIL)
    source.write_bytes(source.read_bytes().replace(b"\0", b"\1"))  # gap != data
    data = source.read_bytes()
    staged_size = 3 * TAIL - BLOCK
    start = staged_size - gap_end - BLOCK
    content = data[:start] + bytes(BLOCK) + data[start + BLOCK : staged_size]
    assert content != data[:staged_size]
    put(local, staged_of(source), content)
    upload(source)
    assert local(REMOTE).read_bytes() == data


@pytest.mark.parametrize("extra", [1, BLOCK, SIZE])
def test_staged_file_larger_than_the_local_file_is_discarded(server, source, extra):
    stub, local = server
    put(local, staged_of(source), source.read_bytes() + os.urandom(extra))
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()


def test_staged_file_of_another_content_is_discarded(server, source):
    stub, local = server
    put(local, staged_of(source), os.urandom(SIZE - 1))
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()


@pytest.mark.parametrize("blocks", [4, 102, 300])
@pytest.mark.parametrize("where", [0.0, 0.2, 0.5, 0.9, 1.0])
def test_write_error_removes_the_staged_file_and_never_completes(
    server, tmp_path, blocks, where
):
    stub, local = server
    source = make_source(tmp_path, size=blocks * BLOCK - 3)
    size = source.stat().st_size
    staged = staged_of(source)
    stub.write_fail[str(staged)] = min(int(size * where), size - 1)
    with pytest.raises(TransferError):
        upload(source, attempts=1)
    assert not local(staged).exists()
    assert not local(REMOTE).exists()
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()


# A local file that changes between calls.


@pytest.mark.parametrize("new_size", [SIZE, SIZE + 1, SIZE - BLOCK, 2 * SIZE])
def test_changed_local_file_starts_over_and_removes_the_old_staged_file(
    server, source, new_size
):
    stub, local = server
    old = staged_of(source)
    stub.write_cut[str(old)] = BLOCK + 1
    with pytest.raises(TransferError):
        upload(source, attempts=1)
    assert local(old).exists()
    mtime_ns = source.stat().st_mtime_ns
    source.write_bytes(os.urandom(new_size))
    os.utime(source, ns=(mtime_ns + 10**9, mtime_ns + 10**9))
    new = staged_of(source)
    assert new != old
    stub.writes.clear()
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert not local(old).exists()
    assert stub.writes[str(new)][0][0] == 0


def test_changed_local_file_between_attempts_starts_over(server, source, sleeps):
    stub, local = server
    old = staged_of(source)
    stub.write_cut[str(old)] = BLOCK + 1

    def change():
        mtime_ns = source.stat().st_mtime_ns
        source.write_bytes(os.urandom(SIZE))
        os.utime(source, ns=(mtime_ns + 10**9, mtime_ns + 10**9))

    sleeps.between_attempts.append(change)
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert not local(old).exists()


@pytest.mark.xfail(
    strict=True,
    reason="design limit, deferred: the staged name holds only the local size and "
    "mtime (owner's decision on #22), and only the last MiB is compared, so an "
    "edit that keeps both and spares the tail is continued; documented in the "
    "README",
)
def test_local_file_edited_with_its_mtime_kept_is_never_mixed(server, tmp_path):
    # Tools such as cp -p or rsync -t keep the mtime. The first MiB changes; the
    # tail the upload compares does not.
    stub, local = server
    source = make_source(tmp_path, size=3 * TAIL)
    old = source.read_bytes()
    # What an interrupted upload of the old content left. Placed directly: a cut
    # connection can stall until the client's timeout on a slow runner.
    put(local, staged_of(source), old[: 2 * TAIL + 5])
    status = source.stat()
    new = os.urandom(TAIL) + old[TAIL:]
    source.write_bytes(new)
    os.utime(source, ns=(status.st_atime_ns, status.st_mtime_ns))
    upload(source)
    assert local(REMOTE).read_bytes() == new


# The #16 rules through resume.


def test_key_appearing_between_attempts_is_refused_without_archive(
    server, source, sleeps
):
    stub, local = server
    stub.write_cut[str(staged_of(source))] = BLOCK
    sleeps.between_attempts.append(lambda: put(local, REMOTE, b"theirs"))
    with pytest.raises(AlreadyOnServerError) as caught:
        upload(source)
    assert local(REMOTE).read_bytes() == b"theirs"
    assert str(staged_of(source)) in str(caught.value)
    assert stub.operations["posix-rename"] == 0


def test_key_appearing_between_attempts_is_archived_before_replacing(
    server, source, sleeps, monkeypatch
):
    stub, local = server
    stub.write_cut[str(staged_of(source))] = BLOCK
    sleeps.between_attempts.append(lambda: put(local, REMOTE, b"theirs"))
    archived_first = []
    real = paramiko.SFTPClient.posix_rename

    def posix_rename(sftp, old, new):
        archived_first.append(local(ARCHIVE).exists())
        return real(sftp, old, new)

    monkeypatch.setattr(paramiko.SFTPClient, "posix_rename", posix_rename)
    upload(source, archive_to=ARCHIVE)
    assert archived_first == [True]
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert local(ARCHIVE).read_bytes() == b"theirs"


def test_archive_appearing_between_attempts_is_refused(server, source, sleeps):
    stub, local = server
    put(local, REMOTE, b"old data")
    stub.write_cut[str(staged_of(source))] = BLOCK
    sleeps.between_attempts.append(lambda: put(local, ARCHIVE, b"someone's"))
    with pytest.raises(TransferError, match="already on the server"):
        upload(source, archive_to=ARCHIVE)
    assert local(REMOTE).read_bytes() == b"old data"
    assert local(ARCHIVE).read_bytes() == b"someone's"


def test_key_appearing_during_the_last_write_is_never_replaced(server, source):
    stub, local = server
    stub.on_write = lambda path, offset: (
        offset + BLOCK >= SIZE and put(local, REMOTE, b"theirs")
    )
    with pytest.raises(TransferError):
        upload(source)
    assert local(REMOTE).read_bytes() == b"theirs"


def test_resumed_replacement_without_archive_is_refused_before_sending(server, source):
    stub, local = server
    put(local, staged_of(source), source.read_bytes()[: 2 * BLOCK])
    put(local, REMOTE, b"old data")
    with pytest.raises(AlreadyOnServerError):
        upload(source)
    assert local(REMOTE).read_bytes() == b"old data"
    assert stub.writes == {}


# Staged paths: no collisions, no way out.


def test_staged_paths_of_keys_trees_and_clients_never_collide(server, tmp_path):
    stub, local = server
    settings = _config.settings()
    remotes = [
        _paths.private_remote(settings, "renate-od", "a/x.h5"),
        _paths.private_remote(settings, "renate-od", "b/x.h5"),
        _paths.private_remote(settings, "renate-od", "x.h5"),
        _paths.private_remote(settings, "neuro_bes", "a/x.h5"),
        _paths.private_remote(settings, "renate", "od/a/x.h5"),
        _paths.public_remote(settings, "renate-od", "a/x.h5"),
    ]
    sources = []
    for index in range(len(remotes)):
        source = make_source(tmp_path / str(index))
        os.utime(source, ns=(OLD * 10**9, OLD * 10**9))  # the same version name
        sources.append(source)
    staged = [staged_of(s, r) for s, r in zip(sources, remotes, strict=True)]
    assert len(set(staged)) == len(staged)
    for path in staged:
        assert path.parts[0] == settings["staging_root"]
    for source, remote, path in zip(sources, remotes, staged, strict=True):
        stub.write_cut[str(path)] = BLOCK + 3
        with pytest.raises(TransferError):
            upload(source, remote, attempts=1)
    for source, remote in zip(sources, remotes, strict=True):
        upload(source, remote)
    for source, remote in zip(sources, remotes, strict=True):
        assert local(remote).read_bytes() == source.read_bytes()


@pytest.mark.parametrize(
    "key", ["../x.h5", "a/../../x.h5", "/etc/x.h5", "..", "a/./x.h5", "a\\..\\x"]
)
def test_crafted_key_never_reaches_the_server(server, key):
    stub, local = server
    client = DataClient("renate-od")
    with pytest.raises(PathError):
        client.upload(key)
    assert stub.connections == 0


@pytest.mark.parametrize(
    "remote",
    ["/etc/passwd", "/../etc/passwd", "private_html/../../etc/x", "a/b/../../../x"],
)
def test_staged_path_stays_below_the_staging_root(remote):
    settings = _config.settings()
    try:
        staged = _paths.staged_path(settings, PurePosixPath(remote), 1, 2)
    except PathError:
        return
    assert ".." not in staged.parts
    assert staged.parts[0] == settings["staging_root"]


@pytest.mark.parametrize("staging_root", ["", "public_html", "public_html/stage"])
def test_staging_root_inside_a_served_tree_never_gets_partial_files(
    server, tmp_path, staging_root
):
    # The staging folder must be outside the served tree; a setting that puts it
    # there should be refused before a partial file is written.
    stub, local = server
    update_config(staging_root=staging_root)
    client = DataClient("renate-od")
    source = client.local_path("a.h5", private=False)
    source.parent.mkdir(parents=True)
    source.write_bytes(os.urandom(SIZE))
    stub.on_write = lambda path, offset: stub.drop_connections()
    with pytest.raises((TransferError, PathError, ConfigError)):
        client.upload("a.h5", private=False)
    assert list(local("public_html").rglob("*.part")) == []


# Public uploads.


@pytest.mark.parametrize("cut", [0, BLOCK, SIZE - 1])
def test_public_upload_never_leaves_a_partial_in_the_public_tree(server, cut):
    stub, local = server
    client = DataClient("renate-od")
    source = client.local_path("a/b.h5", private=False)
    source.parent.mkdir(parents=True)
    source.write_bytes(os.urandom(SIZE))
    remote = _paths.public_remote(_config.settings(), "renate-od", "a/b.h5")
    stub.write_cut[str(staged_of(source, remote))] = cut
    seen = []
    stub.on_write = lambda path, offset: seen.append(
        sorted(p.name for p in local("public_html").rglob("*") if p.is_file())
    )
    data = source.read_bytes()
    client.upload("a/b.h5", private=False)  # cut once, resumed by the retry
    assert stub.connections == 2
    assert seen and all(names == [] for names in seen)
    files = [p for p in local("public_html").rglob("*") if p.is_file()]
    assert files == [local(remote)]
    assert local(remote).read_bytes() == data


# Retries, progress, Ctrl-C.


@pytest.mark.parametrize("attempts", [1, 2, 4])
def test_retries_stay_bounded_when_every_write_drops(
    server, tmp_path, attempts, sleeps
):
    stub, local = server
    source = make_source(tmp_path, size=200 * BLOCK)
    stub.on_write = lambda path, offset: stub.drop_connections()
    try:
        upload(source, attempts=attempts)
    except TransferError as error:
        assert "continues it" in str(error)
        assert not local(REMOTE).exists()
    else:
        assert local(REMOTE).read_bytes() == source.read_bytes()
    assert stub.connections <= attempts
    assert len(sleeps) <= attempts - 1


def record_progress(monkeypatch):
    calls = []
    real = _config.progress

    def progress(verb, name, total, done=0):
        callback = real(verb, name, total, done=done)
        calls.append({"done": done, "total": total, "values": []})

        def report(value, total=None):
            calls[-1]["values"].append(value)
            return callback(value, total)

        return report

    monkeypatch.setattr(_config, "progress", progress)
    return calls


@pytest.mark.parametrize("offset", [1, BLOCK, 2 * BLOCK + 1, SIZE - 1])
def test_progress_counts_the_resumed_offset(server, source, monkeypatch, offset):
    stub, local = server
    put(local, staged_of(source), source.read_bytes()[:offset])
    calls = record_progress(monkeypatch)
    upload(source)
    (call,) = calls
    assert call["done"] == offset
    assert call["total"] == SIZE
    assert call["values"][0] > offset
    assert call["values"][-1] == SIZE
    assert call["values"] == sorted(call["values"])


def interrupt_at(monkeypatch, byte):
    real = _config.progress

    def progress(verb, name, total, done=0):
        callback = real(verb, name, total, done=done)

        def report(value, total=None):
            if value >= byte:
                raise KeyboardInterrupt
            return callback(value, total)

        return report

    monkeypatch.setattr(_config, "progress", progress)


@pytest.mark.parametrize("byte", [1, BLOCK, 2 * BLOCK, SIZE])
def test_ctrl_c_keeps_the_staged_file_and_the_next_upload_resumes(
    server, source, caplog, byte
):
    stub, local = server
    staged = staged_of(source)
    with pytest.MonkeyPatch.context() as patch, pytest.raises(KeyboardInterrupt):
        interrupt_at(patch, byte)
        upload(source)
    assert not local(REMOTE).exists()
    kept = local(staged).read_bytes()
    assert kept and source.read_bytes().startswith(kept)
    assert "continues it" in caplog.text
    stub.writes.clear()
    upload(source)
    assert local(REMOTE).read_bytes() == source.read_bytes()
    assert [w for w in stub.writes[str(staged)] if w[0] < len(kept)] == []


# Server cleanup.


def place(path, content=b"x", mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, (mtime, mtime))
    return path


@pytest.fixture
def layout(server):
    """Old staged files of renate-od, and old files cleanup must never touch."""
    stub, local = server
    staging = local(".plasmasds_partial")
    mine = [
        staging / "private_html" / "renate-od" / "a" / ".x.h5.8-123.part",
        staging / "private_html" / "renate-od" / ".y.h5.1-2.part",
        staging / "public_html" / "renate-od" / "b" / "c" / ".z.h5.0-0.part",
    ]
    never = [
        staging / "private_html" / "renate-od2" / ".x.h5.8-1.part",
        staging / "private_html" / "renate" / ".x.h5.8-1.part",
        staging / "private_html" / ".x.h5.8-1.part",
        staging / ".x.h5.8-1.part",
        staging / "other_html" / "renate-od" / ".x.h5.8-1.part",
        local("private_html/renate-od/.x.h5.8-1.part"),
        local("public_html/renate-od/.x.h5.8-1.part"),
        local("private_html/renate-od/x.h5"),
        staging / "private_html" / "renate-od" / "x.h5.8-1.part",
        staging / "private_html" / "renate-od" / ".x.h5.8-1.part.bak",
        staging / "private_html" / "renate-od" / ".x.h5.81.part",
        staging / "private_html" / "renate-od" / ".x.h5.a-1.part",
        staging / "private_html" / "renate-od" / ".8-1.part",
        staging / "private_html" / "renate-od" / ".x.h5.lock",
        staging / "private_html" / "renate-od" / "notes.txt",
    ]
    for path in mine + never:
        place(path)
    return stub, local, mine, never


def as_remote(local, path):
    root = local("")
    return PurePosixPath(path.relative_to(root).as_posix())


def test_cleanup_removes_only_old_staged_files_of_the_client(layout):
    stub, local, mine, never = layout
    removed = DataClient("renate-od").remove_partial_files(server=True)
    assert removed == sorted(as_remote(local, p) for p in mine)
    assert not any(p.exists() for p in mine)
    assert all(p.exists() for p in never)


@pytest.mark.parametrize("age", [0, 1, HOUR // 2, HOUR - 1])
def test_cleanup_never_removes_a_staged_file_younger_than_an_hour(
    layout, monkeypatch, age
):
    stub, local, mine, never = layout
    now = OLD + 10 * HOUR
    for path in mine:
        os.utime(path, (now - age, now - age))
    monkeypatch.setattr(_sftp, "_now", lambda: now)
    assert DataClient("renate-od").remove_partial_files(server=True) == []
    assert all(p.exists() for p in mine + never)


def test_cleanup_removes_a_staged_file_an_hour_old(layout, monkeypatch):
    stub, local, mine, never = layout
    now = OLD + 10 * HOUR
    for path in mine:
        os.utime(path, (now - HOUR, now - HOUR))
    monkeypatch.setattr(_sftp, "_now", lambda: now)
    assert len(DataClient("renate-od").remove_partial_files(server=True)) == 3


def test_cleanup_dry_run_removes_nothing(layout):
    stub, local, mine, never = layout
    client = DataClient("renate-od")
    found = client.remove_partial_files(server=True, dry_run=True)
    assert found == sorted(as_remote(local, p) for p in mine)
    assert all(p.exists() for p in mine + never)
    assert stub.operations["remove"] == 0


def test_cleanup_does_not_follow_links_out_of_the_staging_folder(layout):
    stub, local, mine, never = layout
    folder = local(".plasmasds_partial/private_html/renate-od")
    os.symlink(local("private_html/renate-od"), folder / "linked")
    target = local("private_html/renate-od/x.h5")
    os.symlink(target, folder / ".w.h5.8-1.part")
    other = local(".plasmasds_partial/private_html/renate")
    os.symlink(other, folder / "sibling")
    DataClient("renate-od").remove_partial_files(server=True)
    assert all(p.exists() for p in never)
    assert (folder / ".w.h5.8-1.part").is_symlink()


def test_cleanup_leaves_a_folder_named_like_a_staged_file(layout):
    stub, local, mine, never = layout
    folder = local(".plasmasds_partial/private_html/renate-od/.q.h5.1-2.part")
    folder.mkdir()
    DataClient("renate-od").remove_partial_files(server=True)
    assert folder.is_dir()


@pytest.mark.parametrize("access", ["public", "local"])
def test_cleanup_respects_server_access(layout, monkeypatch, access):
    stub, local, mine, never = layout
    client = DataClient("renate-od")
    partial = place(client.local_path("b.h5").parent / ".b.h5.4-5.part")
    monkeypatch.setenv("PLASMASDS_SERVER_ACCESS", access)
    with pytest.raises(AuthError):
        client.remove_partial_files(server=True)
    with pytest.raises(AuthError):
        client.remove_partial_files(server=True, dry_run=True)
    assert partial.exists()
    assert all(p.exists() for p in mine + never)
    assert stub.connections == 0
