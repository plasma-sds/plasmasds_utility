import os
import types
from pathlib import PurePosixPath

import pytest

import plasmasds_utility.client as client_module
from plasmasds_utility import (
    AlreadyOnServerError,
    AuthError,
    DataClient,
    PathError,
    TransferError,
    _sftp,
)

OLD = 1_500_000_000


@pytest.fixture
def server(sftp_server, tmp_path):
    """The test server, and its directory."""
    return sftp_server, tmp_path / "server"


def place(path, body, mtime=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))


def test_upload_sends_the_private_copy_to_the_private_tree(server):
    stub, root = server
    client = DataClient("renate-od")
    local = client.local_path("a/b.h5")
    place(local, b"mine")
    assert client.upload("a/b.h5") is None
    remote = root / "private_html" / "renate-od" / "a" / "b.h5"
    assert remote.read_bytes() == b"mine"
    assert not (root / "public_html").exists()


def test_upload_sends_the_public_copy_to_the_public_tree(server):
    stub, root = server
    client = DataClient("renate-od")
    place(client.local_path("a.h5", private=False), b"open")
    client.upload("a.h5", private=False)
    assert (root / "public_html" / "renate-od" / "a.h5").read_bytes() == b"open"
    assert not (root / "private_html").exists()


def test_local_copy_gets_the_upload_time(server):
    stub, root = server
    client = DataClient("renate-od")
    local = client.local_path("a.h5")
    place(local, b"mine")
    client.upload("a.h5")
    remote = root / "private_html" / "renate-od" / "a.h5"
    assert local.stat().st_mtime == int(remote.stat().st_mtime)
    assert local.stat().st_mtime != OLD
    # The uploader's own copy now counts as up to date: no download is tried.
    stub.denied_open.add("private_html/renate-od/a.h5")
    assert client.get("a.h5", update="if_newer").read_bytes() == b"mine"


def test_failure_to_set_the_local_time_only_warns(server, monkeypatch, caplog):
    client = DataClient("renate-od")
    place(client.local_path("a.h5"), b"mine")

    def refuse(*args):
        raise PermissionError("read-only")

    monkeypatch.setattr(client_module.os, "utime", refuse)
    client.upload("a.h5")
    assert "cannot give" in caplog.text
    assert "upload time" in caplog.text


def test_upload_archives_under_another_key(server):
    stub, root = server
    tree = root / "private_html" / "renate-od"
    place(tree / "actual" / "c.h5", b"old")
    client = DataClient("renate-od")
    place(client.local_path("actual/c.h5"), b"new")
    client.upload("actual/c.h5", archive_to="archive/1.3.1/c.h5")
    assert (tree / "actual" / "c.h5").read_bytes() == b"new"
    assert (tree / "archive" / "1.3.1" / "c.h5").read_bytes() == b"old"


def test_upload_refuses_to_replace_without_archiving(server):
    stub, root = server
    tree = root / "private_html" / "renate-od"
    place(tree / "a.h5", b"old")
    client = DataClient("renate-od")
    local = client.local_path("a.h5")
    place(local, b"new")
    with pytest.raises(AlreadyOnServerError, match="already on the server"):
        client.upload("a.h5")
    assert (tree / "a.h5").read_bytes() == b"old"
    assert local.stat().st_mtime == OLD


def test_missing_local_copy_is_refused_before_connecting(server):
    stub, root = server
    with pytest.raises(PathError, match=r"cannot upload 'a.h5': .* is not a file"):
        DataClient("renate-od").upload("a.h5")
    assert stub.connections == 0


@pytest.mark.parametrize(
    ("key", "archive_to", "message"),
    [
        ("../a.h5", None, "invalid data key '../a.h5'"),
        ("a.h5", "/abs.h5", "invalid data key '/abs.h5'"),
        ("a.h5", "a.h5", "under its own key"),
    ],
)
def test_invalid_keys_are_refused_before_connecting(server, key, archive_to, message):
    stub, root = server
    client = DataClient("renate-od")
    place(client.local_path("a.h5"), b"mine")
    with pytest.raises(PathError, match=message):
        client.upload(key, archive_to=archive_to)
    assert stub.connections == 0


@pytest.mark.parametrize("private", [None, 0, "yes"])
def test_private_must_be_true_or_false(server, private):
    stub, root = server
    client = DataClient("renate-od")
    place(client.local_path("a.h5", private=False), b"open")
    with pytest.raises(ValueError, match="private must be True or False"):
        client.upload("a.h5", private=private)
    assert stub.connections == 0


# Removing staged files on the server.

HOUR = 3600


def staged_files(root, prefix="renate-od"):
    """Staged files of prefix in both trees, and files that only look similar."""
    staging = root / ".plasmasds_partial"
    files = {
        "old": [
            staging / "private_html" / prefix / "a" / ".x.h5.8-123.part",
            staging / "public_html" / prefix / ".y.h5.1-2.part",
        ],
        "young": [staging / "private_html" / prefix / ".z.h5.8-456.part"],
        "other": [
            staging / "private_html" / prefix / "a" / "x.h5",
            staging / "private_html" / prefix / ".x.h5.lock",
            staging / "private_html" / prefix / ".x.h5.abcdef12.part",
            staging / "private_html" / "renate" / ".x.h5.8-1.part",  # another prefix
            root / "private_html" / prefix / ".x.h5.8-1.part",  # not staging
        ],
    }
    for paths in files.values():
        for path in paths:
            place(path, b"x")
    for path in files["young"]:
        os.utime(path)  # now
    return files


def test_remove_partial_files_on_the_server_removes_old_staged_files(server):
    stub, root = server
    files = staged_files(root)
    removed = DataClient("renate-od").remove_partial_files(server=True)
    assert removed == sorted(
        PurePosixPath(p.relative_to(root).as_posix()) for p in files["old"]
    )
    assert not any(p.exists() for p in files["old"])
    assert all(p.exists() for p in files["young"] + files["other"])


def test_staged_file_younger_than_an_hour_is_kept(server, monkeypatch):
    stub, root = server
    files = staged_files(root)
    monkeypatch.setattr(_sftp, "_now", lambda: OLD + HOUR - 1)
    assert DataClient("renate-od").remove_partial_files(server=True) == []
    monkeypatch.setattr(_sftp, "_now", lambda: OLD + HOUR)
    assert len(DataClient("renate-od").remove_partial_files(server=True)) == 2
    assert all(p.exists() for p in files["young"] + files["other"])


def test_dry_run_on_the_server_lists_and_keeps_every_staged_file(server):
    stub, root = server
    files = staged_files(root)
    client = DataClient("renate-od")
    partial = client.local_path("b.h5").parent / ".b.h5.4-5.part"
    place(partial, b"part")
    found = client.remove_partial_files(dry_run=True, server=True)
    staged = sorted(
        PurePosixPath(p.relative_to(root).as_posix())
        for p in files["old"] + files["young"]
    )
    assert found == [partial, *staged]
    assert all(p.exists() for kind in files.values() for p in kind)
    assert partial.exists()


def test_without_server_the_server_is_not_contacted(server):
    stub, root = server
    staged_files(root)
    assert DataClient("renate-od").remove_partial_files() == []
    assert stub.connections == 0


def test_missing_staging_folder_has_no_staged_files(server):
    assert DataClient("renate-od").remove_partial_files(server=True) == []


def test_links_in_the_staging_folder_are_not_followed(server):
    stub, root = server
    outside = root / "elsewhere"
    place(outside / ".x.h5.8-1.part", b"x")
    staging = root / ".plasmasds_partial" / "private_html" / "renate-od"
    staging.mkdir(parents=True)
    try:
        (staging / "link").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot make symbolic links here")
    assert DataClient("renate-od").remove_partial_files(server=True) == []
    assert (outside / ".x.h5.8-1.part").exists()


@pytest.mark.parametrize("access", ["public", "local"])
def test_server_cleanup_respects_server_access(server, monkeypatch, access):
    stub, root = server
    files = staged_files(root)
    client = DataClient("renate-od")
    partial = client.local_path("b.h5").parent / ".b.h5.4-5.part"
    place(partial, b"part")
    monkeypatch.setenv("PLASMASDS_SERVER_ACCESS", access)
    with pytest.raises(AuthError, match="PLASMASDS_SERVER_ACCESS"):
        client.remove_partial_files(server=True)
    assert partial.exists()  # nothing removed before the refusal
    assert all(p.exists() for p in files["old"])
    assert stub.connections == 0


def test_staged_file_of_an_interrupted_upload_is_removed_after_an_hour(
    server, monkeypatch
):
    stub, root = server
    client = DataClient("renate-od")
    place(client.local_path("a.h5"), os.urandom(100_000))

    def cut(path, offset):
        stub.drop_connections()

    stub.on_write = cut
    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=lambda s: None))
    with pytest.raises(TransferError, match="continues it"):
        client.upload("a.h5")
    stub.on_write = None
    staging = root / ".plasmasds_partial"
    (staged,) = [p for p in staging.rglob("*.part")]
    assert client.remove_partial_files(server=True) == []  # still young
    written = staged.stat().st_mtime
    monkeypatch.setattr(_sftp, "_now", lambda: written + HOUR)
    removed = client.remove_partial_files(server=True)
    assert removed == [PurePosixPath(staged.relative_to(root).as_posix())]
    assert not (root / "private_html" / "renate-od" / "a.h5").exists()
