"""Tests against the real data server.

``network``: public downloads over HTTPS. They run by default, so CI checks public
access on every push (#6). Offline, run
``pixi run test -m "not private and not network"``.

``private``: downloads and uploads over SFTP with a real key; deselected by default. Run
``PLASMASDS_TEST_SSH_KEY=/path/to/key pixi run test -m private``. The test home has no
``known_hosts``, so these also check the host key shipped with the package.
"""

import os
import time
import urllib.request
import uuid
from pathlib import PurePosixPath

import paramiko
import pytest

import plasmasds_utility
from plasmasds_utility import (
    AlreadyOnServerError,
    DataClient,
    _config,
    _files,
    _https,
    _paths,
    _sftp,
    client,
)

# renate's own access-test files, unchanged since 2018.
PUBLIC_KEY = "test_dataset/access_tests/public_test.txt"
PRIVATE_KEY = "test_dataset/access_tests/private_test.txt"

# Expanded now, before the test home replaces HOME.
SSH_KEY = os.path.expanduser(os.environ.get("PLASMASDS_TEST_SSH_KEY", ""))


@pytest.mark.network
def test_public_download_from_the_data_server(home):
    client = DataClient("renate-od", working_dir=home / "data")
    path = client.get(PUBLIC_KEY, private=False)  # no SSH involved
    assert path == client.local_path(PUBLIC_KEY, private=False)
    assert path.read_bytes() == b"Data access test file"
    assert path.stat().st_mtime == 1519422481  # Last-Modified: 2018-02-23 21:48:01 UTC
    # Up to date: the HEAD check leaves it alone.
    assert client.get(PUBLIC_KEY, private=False, update="if_newer") == path
    assert path.stat().st_mtime == 1519422481
    # Out of date (older and a different size): downloaded again.
    path.write_bytes(b"stale")
    os.utime(path, (1_000_000_000, 1_000_000_000))
    client.get(PUBLIC_KEY, private=False, update="if_newer")
    assert path.read_bytes() == b"Data access test file"
    assert path.stat().st_mtime == 1519422481


@pytest.mark.private
def test_private_download_from_the_data_server(home):
    if not SSH_KEY:
        pytest.skip("set PLASMASDS_TEST_SSH_KEY to a key for the private data server")
    plasmasds_utility.set_ssh_key(SSH_KEY)
    client = DataClient("renate-od", working_dir=home / "data")
    path = client.get(PRIVATE_KEY, private=True)
    assert path == client.local_path(PRIVATE_KEY, private=True)
    assert path.stat().st_size == 21
    assert time.gmtime(path.stat().st_mtime)[:3] == (2018, 2, 23)
    assert not client.local_path(PRIVATE_KEY, private=False).exists()
    server_mtime = path.stat().st_mtime
    # Up to date: the SFTP stat check leaves it alone.
    client.get(PRIVATE_KEY, private=True, update="if_newer")
    assert path.stat().st_mtime == server_mtime
    # Out of date: check_updates downloads it again.
    path.write_bytes(b"stale")
    os.utime(path, (1_000_000_000, 1_000_000_000))
    assert client.check_updates() == [path]
    assert path.stat().st_size == 21
    assert path.stat().st_mtime == server_mtime


@pytest.mark.private
def test_private_download_resumes_from_a_partial_file(home):
    if not SSH_KEY:
        pytest.skip("set PLASMASDS_TEST_SSH_KEY to a key for the private data server")
    plasmasds_utility.set_ssh_key(SSH_KEY)
    client = DataClient("renate-od", working_dir=home / "data")
    path = client.get(PRIVATE_KEY, private=True)
    body, mtime = path.read_bytes(), int(path.stat().st_mtime)
    # What an interrupted download of the same server file leaves: the first
    # bytes, under the partial name. The real server must serve the rest.
    partial = _files.partial_path(path, len(body), mtime)
    partial.write_bytes(body[:7])
    path.unlink()
    assert client.get(PRIVATE_KEY, private=True) == path
    assert path.read_bytes() == body
    assert int(path.stat().st_mtime) == mtime
    assert not partial.exists()
    assert client.remove_partial_files(dry_run=True) == []


@pytest.fixture
def server_files():
    """Unique names in the test folders on the server, removed afterwards.

    Yields a function giving the server path of a name in one tree. The test
    folders (``plasmasds_utility/test`` in both trees) were made for these tests.
    Staged files with these names in the staging folder are removed too.
    Removal uses its own session; anything it cannot remove is reported, for an
    admin to delete.
    """
    if not SSH_KEY:
        pytest.skip("set PLASMASDS_TEST_SSH_KEY to a key for the private data server")
    tag = uuid.uuid4().hex[:12]
    settings = _config.settings()
    yield lambda tree, name: PurePosixPath(
        settings[f"{tree}_root"], "plasmasds_utility", "test", f"{tag}-{name}"
    )
    key = paramiko.PKey.from_path(SSH_KEY)
    client, sftp = _sftp._connect(settings, 30, key)
    left = []
    try:
        for tree in ("private", "public"):
            test = PurePosixPath(settings[f"{tree}_root"], "plasmasds_utility", "test")
            for folder in (test, _paths.staging_folder(settings, test)):
                try:
                    names = sftp.listdir(str(folder))
                except FileNotFoundError:
                    continue
                for name in names:
                    if tag in name:
                        try:
                            sftp.remove(f"{folder}/{name}")
                        except OSError:
                            left.append(f"{folder}/{name}")
    finally:
        client.close()
    assert not left, f"cannot remove test files from the server: {left}"


@pytest.mark.private
def test_upload_to_the_data_server(home, server_files):
    plasmasds_utility.set_ssh_key(SSH_KEY)
    client = DataClient("plasmasds_utility", working_dir=home / "data")
    settings = _config.settings()
    key = f"test/{server_files('private', 'data.txt').name}"
    old = f"test/{server_files('private', 'data.old.txt').name}"
    local = client.local_path(key)
    local.parent.mkdir(parents=True)
    local.write_bytes(b"first")
    client.upload(key)
    remote = server_files("private", "data.txt")
    size, mtime = _sftp.stat(settings, remote)
    assert size == 5
    assert local.stat().st_mtime == mtime
    with pytest.raises(AlreadyOnServerError, match="already on the server"):
        client.upload(key)
    local.write_bytes(b"second")
    client.upload(key, archive_to=old)
    assert _sftp.stat(settings, remote)[0] == 6
    assert _sftp.stat(settings, server_files("private", "data.old.txt"))[0] == 5
    # Public: Apache serves the uploaded file (mode 0644, in a 0755 folder).
    public = client.local_path(key, private=False)
    public.parent.mkdir(parents=True)
    public.write_bytes(b"public")
    client.upload(key, private=False)
    size, _ = _https.head(_paths.public_url(settings, client.prefix, key))
    assert size == 6
    # on_server asks both servers (#44).
    assert client.on_server(key) is True
    assert client.on_server(key, private=False) is True
    assert client.on_server(old + ".missing") is False


@pytest.mark.private
def test_upload_resumes_from_a_staged_file(home, server_files):
    plasmasds_utility.set_ssh_key(SSH_KEY)
    client = DataClient("plasmasds_utility", working_dir=home / "data")
    settings = _config.settings()
    remote = server_files("private", "resumed.bin")
    key = f"test/{remote.name}"
    local = client.local_path(key)
    local.parent.mkdir(parents=True)
    body = os.urandom(100_000)
    local.write_bytes(body)
    status = local.stat()
    staged = _paths.staged_path(settings, remote, status.st_size, status.st_mtime_ns)
    # What an interrupted upload of the same local file leaves: the first bytes,
    # under the staged name. The real server must take the rest and the rename
    # from the staging folder into the served tree.
    ssh, sftp = _sftp._connect(settings, 30, paramiko.PKey.from_path(SSH_KEY))
    try:
        _sftp._make_dirs(sftp, staged.parent)
        with sftp.open(str(staged), "wb") as file:
            file.write(body[:40_000])
    finally:
        ssh.close()
    client.upload(key)
    assert _sftp.stat(settings, remote)[0] == len(body)
    assert not _sftp.exists(settings, staged)
    copy = DataClient("plasmasds_utility", working_dir=home / "copy")
    assert copy.get(key, private=True).read_bytes() == body


@pytest.mark.network
def test_public_connection_test_file(home):
    # Over HTTPS only: CI never contacts the SFTP server (decided on #17).
    url = _paths.public_url(_config.settings(), *client._CONNECTION_TEST)
    target = _https.download(url, home / "connection_test.txt")
    assert target.read_bytes() == client._CONNECTION_TEXT


@pytest.mark.network
def test_public_download_resumes_from_a_partial_file(home, monkeypatch):
    url = _paths.public_url(_config.settings(), *client._CONNECTION_TEST)
    size, mtime = _https.head(url)
    with urllib.request.urlopen(url, timeout=30) as response:
        body = response.read()
    assert len(body) == size
    target = home / "connection_test.txt"
    statuses = []
    real = urllib.request.urlopen

    def spy(*args, **kwargs):
        response = real(*args, **kwargs)
        statuses.append(response.status)
        return response

    monkeypatch.setattr(urllib.request, "urlopen", spy)
    for offset in (1, size // 2, size - 1, size):
        _files.partial_path(target, size, int(mtime)).write_bytes(body[:offset])
        statuses.clear()
        _https.download(url, target)
        assert statuses == [206]  # the rest, not the whole file again
        assert target.read_bytes() == body
        assert target.stat().st_mtime == mtime
        assert _files.partial_files(target) == []
        target.unlink()


@pytest.mark.private
def test_check_connection_against_the_data_server(home, capsys):
    if not SSH_KEY:
        pytest.skip("set PLASMASDS_TEST_SSH_KEY to a key for the private data server")
    plasmasds_utility.set_ssh_key(SSH_KEY)
    plasmasds_utility.check_connection()
    out = capsys.readouterr().out
    assert "public data (HTTPS): ok" in out
    assert "private data (SFTP): ok" in out
