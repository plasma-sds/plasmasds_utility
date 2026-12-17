import logging
import os
import socket
import threading
import time
import types
from pathlib import Path, PurePosixPath

import paramiko
import pytest
from conftest import FakeAgent, write_config

from plasmasds_utility import (
    AuthError,
    ConfigError,
    PathError,
    TransferError,
    _config,
    _files,
    _sftp,
)

REMOTE = PurePosixPath("private_html/renate-od/a/x.h5")
TIMESTAMP = 1519422481


@pytest.fixture
def sleeps(monkeypatch):
    """Record the backoff waits instead of sleeping."""
    calls = []
    monkeypatch.setattr(_sftp, "time", types.SimpleNamespace(sleep=calls.append))
    return calls


@pytest.fixture
def served(sftp_server, tmp_path):
    """Put REMOTE on the server, with a known content and mtime."""
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"private data")
    os.utime(path, (TIMESTAMP, TIMESTAMP))
    return sftp_server


def download(target, **kwargs):
    return _sftp.download(_config.settings(), REMOTE, target, **kwargs)


def leftovers(directory):
    return [p.name for p in directory.rglob("*.part")]


def test_download_writes_the_file_with_the_server_mtime(served, home, sleeps):
    target = home / "out" / "x.h5"
    assert download(target) == target
    assert target.read_bytes() == b"private data"
    assert target.stat().st_mtime == TIMESTAMP
    assert leftovers(home) == []
    assert sleeps == []


def test_session_is_reused(served, home):
    download(home / "one.h5")
    download(home / "two.h5")
    assert served.connections == 1


def test_large_file_is_streamed_intact(sftp_server, tmp_path, home):
    body = os.urandom(3 * 1024 * 1024 + 11)
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    target = home / "x.h5"
    download(target)
    assert target.read_bytes() == body


def test_download_prefetches_to_the_end_and_logs_progress(
    sftp_server, tmp_path, home, monkeypatch, caplog
):
    # A bounded prefetch stopped prefetching for good after the first batch of
    # requests and read the rest block by block (#33): check it stays on.
    caplog.set_level(logging.INFO, logger="plasmasds_utility")
    monkeypatch.setattr(_config, "_PROGRESS_SIZE", 1)
    read = paramiko.SFTPFile._read
    stopped = []

    def spy(self, size):
        data = read(self, size)
        if data and not self._prefetching:
            stopped.append(self._realpos)
        return data

    monkeypatch.setattr(paramiko.SFTPFile, "_read", spy)
    body = os.urandom(4 * 1024 * 1024)  # 128 blocks of 32 kB
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(body)
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == body
    assert stopped == []
    messages = [r.getMessage() for r in caplog.records]
    assert f"downloading {REMOTE}: 50 % (2 of 4 MB)" in messages
    assert f"downloading {REMOTE}: 100 % (4 of 4 MB)" in messages


def test_missing_file_is_not_retried(sftp_server, home, sleeps):
    with pytest.raises(TransferError, match="is not on the private server"):
        download(home / "x.h5")
    assert not (home / "x.h5").exists()
    assert sleeps == []


def test_missing_file_is_remembered(sftp_server, home):
    for _ in range(3):
        with pytest.raises(TransferError, match="is not on the private server"):
            download(home / "x.h5")
    assert sftp_server.opens[str(REMOTE)] == 1  # asked once per process


def test_close_all_forgets_missing_files(sftp_server, home):
    with pytest.raises(TransferError):
        download(home / "x.h5")
    _sftp.close_all()
    with pytest.raises(TransferError):
        download(home / "x.h5")
    assert sftp_server.opens[str(REMOTE)] == 2


def test_missing_file_does_not_block_the_server(served, tmp_path, home):
    with pytest.raises(TransferError):
        _sftp.download(_config.settings(), REMOTE.with_name("y.h5"), home / "y.h5")
    download(home / "x.h5")  # the server is still usable


def test_denied_file_is_not_retried(served, home, sleeps):
    served.denied.add(str(REMOTE))
    with pytest.raises(TransferError, match="access to .* is denied"):
        download(home / "x.h5")
    assert sleeps == []


def test_file_that_cannot_be_opened_is_not_retried(served, home, sleeps):
    served.denied_open.add(str(REMOTE))  # stat works, open is refused
    with pytest.raises(TransferError, match="access to .* is denied"):
        download(home / "x.h5")
    assert served.connections == 1
    assert sleeps == []
    assert leftovers(home) == []


def test_local_write_failure_is_a_path_error_not_retried(
    served, home, sleeps, monkeypatch
):
    def refuse(*args, **kwargs):
        raise PermissionError("read-only directory")

    monkeypatch.setattr(_files, "_open_at", refuse)
    with pytest.raises(PathError, match=r"cannot write .*x\.h5: read-only"):
        download(home / "x.h5")
    assert served.connections == 1
    assert sleeps == []


def test_truncated_transfer_is_retried_then_reported(served, home, sleeps):
    served.extra_size[str(REMOTE)] = 10
    target = home / "x.h5"
    target.write_bytes(b"previous")
    with pytest.raises(TransferError, match="cut short") as error:
        download(target)
    assert "after 3 attempts" in str(error.value)
    assert target.read_bytes() == b"previous"
    # What arrived is kept for the next download, and the message says where.
    assert leftovers(home) == [".x.h5.22-1519422481.part"]
    assert ".x.h5.22-1519422481.part is kept" in str(error.value)
    assert (home / ".x.h5.22-1519422481.part").read_bytes() == b"private data"
    assert sleeps == [1.0, 2.0]
    assert served.connections == 3  # a new session for each attempt


def test_dropped_connection_is_retried(served, home, sleeps):
    served.fail_connections = 1
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == b"private data"
    assert served.connections == 2
    assert sleeps == [1.0]


def test_closed_session_is_replaced_quietly(served, home, sleeps, caplog):
    download(home / "one.h5")
    client = _sftp._sessions[_sftp._server(_config.settings())][0]
    served.drop_connections()
    deadline = time.monotonic() + 5
    while client.get_transport().is_active() and time.monotonic() < deadline:
        time.sleep(0.01)
    with caplog.at_level(logging.WARNING, logger="plasmasds_utility"):
        download(home / "two.h5")
    assert (home / "two.h5").read_bytes() == b"private data"
    assert served.connections == 2
    assert sleeps == []
    assert "failed" not in caplog.text


def test_sessions_send_keepalives(served, home, monkeypatch):
    intervals = []
    original = paramiko.Transport.set_keepalive

    def spy(self, interval):
        intervals.append(interval)
        original(self, interval)

    monkeypatch.setattr(paramiko.Transport, "set_keepalive", spy)
    download(home / "x.h5")
    assert intervals == [60]


def test_silent_server_times_out(home, sleeps):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    held = []
    threading.Thread(target=lambda: held.append(listener.accept()), daemon=True).start()
    write_config(host="127.0.0.1", port=listener.getsockname()[1])
    try:
        with pytest.raises(TransferError, match="after 2 attempts"):
            download(home / "x.h5", timeout=0.2, attempts=2)
    finally:
        listener.close()
    assert sleeps == [1.0]


def test_unknown_host_is_rejected(served, home, sleeps):
    write_config(
        host="127.0.0.1", port=served.port, ssh_key=str(served.key_file), host_keys=[]
    )
    with pytest.raises(AuthError, match="is not a known host"):
        download(home / "x.h5")
    assert not (home / "x.h5").exists()
    assert sleeps == []


def test_wrong_shipped_host_key_is_rejected(served, home, sleeps):
    other = paramiko.RSAKey.generate(1024)
    write_config(
        host="127.0.0.1",
        port=served.port,
        ssh_key=str(served.key_file),
        host_keys=[f"ssh-rsa {other.get_base64()}"],
    )
    with pytest.raises(AuthError, match="does not match"):
        download(home / "x.h5")
    assert sleeps == []


def test_known_hosts_entry_is_used(served, home, ssh_keys):
    host_key, _ = ssh_keys
    known_hosts = home / ".ssh" / "known_hosts"
    known_hosts.write_text(
        f"[127.0.0.1]:{served.port} ssh-rsa {host_key.get_base64()}\n", "utf-8"
    )
    write_config(
        host="127.0.0.1", port=served.port, ssh_key=str(served.key_file), host_keys=[]
    )
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == b"private data"


def test_stale_known_hosts_entry_wins_over_the_shipped_key(served, home):
    other = paramiko.RSAKey.generate(1024)
    known_hosts = home / ".ssh" / "known_hosts"
    known_hosts.write_text(
        f"[127.0.0.1]:{served.port} ssh-rsa {other.get_base64()}\n", "utf-8"
    )
    with pytest.raises(AuthError, match=r"remove its line from ~/\.ssh/known_hosts"):
        download(home / "x.h5")


def test_rejected_key_is_reported_and_remembered(served, home, sleeps):
    other = paramiko.RSAKey.generate(1024)
    other_file = home / ".ssh" / "other_key"
    other.write_private_key_file(str(other_file))
    settings = _config.settings()
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=settings["host_keys"],
        ssh_key=str(other_file),
    )
    with pytest.raises(AuthError, match="SSH login as data@"):
        download(home / "x.h5")
    connections = served.connections
    with pytest.raises(AuthError, match="SSH login as data@"):
        download(home / "x.h5")
    assert served.connections == connections  # remembered: no new attempt
    assert sleeps == []


def test_no_key_at_all_fails_at_once(served, home, sleeps):
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
    )
    with pytest.raises(AuthError, match="no SSH key found"):
        download(home / "x.h5")
    assert served.connections == 1
    assert sleeps == []


@pytest.fixture
def agent():
    """The stand-in SSH agent from conftest, empty until keys are put in it."""
    return FakeAgent


def write_locked_key(path, key):
    key.write_private_key_file(str(path), password="pw")
    return path


def test_locked_key_in_the_agent_is_used(served, home, ssh_keys, agent):
    _, client_key = ssh_keys
    locked = write_locked_key(home / ".ssh" / "locked_key", client_key)
    agent.keys.append(client_key)
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
        ssh_key=str(locked),
    )
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == b"private data"


def test_locked_key_not_in_the_agent_fails_without_prompting(
    served, home, ssh_keys, agent, sleeps
):
    _, client_key = ssh_keys
    locked = write_locked_key(home / ".ssh" / "locked_key", client_key)
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
        ssh_key=str(locked),
    )
    with pytest.raises(AuthError) as error:
        download(home / "x.h5")
    message = str(error.value)
    assert f"the SSH key {locked} has a passphrase" in message
    assert "load it with ssh-add" in message
    assert "restart Python (or the Python kernel)" in message
    assert sleeps == []


def test_locked_key_failure_is_remembered(served, home, ssh_keys, agent):
    _, client_key = ssh_keys
    locked = write_locked_key(home / ".ssh" / "locked_key", client_key)
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
        ssh_key=str(locked),
    )
    with pytest.raises(AuthError):
        download(home / "x.h5")
    agent.keys.append(client_key)  # ssh-add after the failure
    connections = served.connections
    with pytest.raises(AuthError, match="has a passphrase"):
        download(home / "x.h5")
    assert served.connections == connections  # remembered until a restart


@pytest.mark.parametrize(
    "setup", ["rejected", "no_key", "unknown_host", "bad_host_key"]
)
def test_remembered_failures_say_to_restart_python(served, home, setup):
    settings = {"host": "127.0.0.1", "port": served.port}
    host_keys = _config.settings()["host_keys"]
    if setup == "rejected":
        other = home / ".ssh" / "other_key"
        paramiko.RSAKey.generate(1024).write_private_key_file(str(other))
        settings.update(host_keys=host_keys, ssh_key=str(other))
    elif setup == "no_key":
        settings.update(host_keys=host_keys)
    elif setup == "unknown_host":
        settings.update(host_keys=[], ssh_key=str(served.key_file))
    else:
        wrong = paramiko.RSAKey.generate(1024)
        settings.update(
            host_keys=[f"ssh-rsa {wrong.get_base64()}"], ssh_key=str(served.key_file)
        )
    write_config(**settings)
    with pytest.raises(AuthError, match=r"restart Python \(or the Python kernel\)"):
        download(home / "x.h5")


def test_remembered_failure_does_not_grow_its_traceback(served, home):
    write_config(
        host="127.0.0.1", port=served.port, host_keys=_config.settings()["host_keys"]
    )
    depths = []
    for _ in range(3):
        with pytest.raises(AuthError) as error:
            download(home / "x.h5")
        depths.append(len(error.traceback))
    assert depths[1] == depths[2]


def test_missing_configured_key_is_a_config_error(served, home):
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
        ssh_key=str(home / "gone"),
    )
    with pytest.raises(ConfigError, match="does not exist"):
        download(home / "x.h5")


@pytest.mark.parametrize("line", ["not a key", "ssh-rsa", "ssh-rsa !!!notbase64"])
def test_invalid_host_key_setting_is_a_config_error(served, home, line):
    write_config(
        host="127.0.0.1",
        port=served.port,
        ssh_key=str(served.key_file),
        host_keys=[line],
    )
    with pytest.raises(ConfigError, match="invalid entry in host_keys"):
        download(home / "x.h5")


@pytest.mark.parametrize(
    "error",
    [
        paramiko.UnknownKeyType(key_type="ssh-dss", key_bytes=b""),
        TypeError("unexpected"),
    ],
)
def test_unsupported_key_is_a_config_error(served, home, monkeypatch, error):
    def fail(path, password=None):
        raise error

    monkeypatch.setattr(paramiko.PKey, "from_path", fail)
    with pytest.raises(ConfigError, match="cannot read .* as an SSH private key"):
        download(home / "x.h5")
    assert served.connections == 0


def test_unreadable_key_file_is_a_config_error(served, home):
    bad = home / ".ssh" / "bad_key"
    bad.write_text("garbage", encoding="utf-8")
    write_config(
        host="127.0.0.1",
        port=served.port,
        host_keys=_config.settings()["host_keys"],
        ssh_key=str(bad),
    )
    with pytest.raises(ConfigError, match="cannot read .* as an SSH private key"):
        download(home / "x.h5")
    assert served.connections == 0


def test_close_all_forgets_sessions_and_failures(served, home):
    download(home / "x.h5")
    _sftp.close_all()
    download(home / "y.h5")
    assert served.connections == 2


def test_shipped_host_key_parses_for_a_non_standard_port():
    (line,) = _config._defaults()["host_keys"]
    name = _sftp._host_name("deep.reak.bme.hu", 72)
    assert name == "[deep.reak.bme.hu]:72"
    entry = paramiko.hostkeys.HostKeyEntry.from_line(f"{name} {line}")
    assert entry.key.get_name() == "ssh-ed25519"
    assert _sftp._host_name("example.org", 22) == "example.org"


def test_attempts_must_be_positive(home):
    with pytest.raises(ValueError, match="attempts must be at least 1"):
        download(home / "x.h5", attempts=0)


def test_stat_returns_size_and_mtime(served):
    assert _sftp.stat(_config.settings(), REMOTE) == (len(b"private data"), TIMESTAMP)
    assert served.stats[str(REMOTE)] == 1


def test_stat_reuses_the_session(served, home):
    download(home / "x.h5")
    _sftp.stat(_config.settings(), REMOTE)
    assert served.connections == 1


def test_stat_of_a_missing_file_is_remembered(sftp_server, sleeps):
    settings = _config.settings()
    for _ in range(2):
        with pytest.raises(_sftp.NotOnServerError):
            _sftp.stat(settings, REMOTE)
    assert sftp_server.stats[str(REMOTE)] == 1
    assert sleeps == []


def test_explicit_check_bypasses_the_missing_file_memory(sftp_server, tmp_path, home):
    settings = _config.settings()
    with pytest.raises(_sftp.NotOnServerError):
        _sftp.stat(settings, REMOTE)
    # The file is uploaded during the session.
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"new")
    with pytest.raises(_sftp.NotOnServerError):
        _sftp.stat(settings, REMOTE)  # still remembered
    assert _sftp.stat(settings, REMOTE, use_cache=False)[0] == 3
    _sftp.stat(settings, REMOTE)  # found again, so no longer remembered as missing
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == b"new"


def test_download_can_bypass_the_missing_file_memory(sftp_server, tmp_path, home):
    with pytest.raises(_sftp.NotOnServerError):
        download(home / "x.h5")
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"new")
    _sftp.download(_config.settings(), REMOTE, home / "x.h5", use_cache=False)
    assert (home / "x.h5").read_bytes() == b"new"


def test_stat_of_a_denied_file(served):
    served.denied.add(str(REMOTE))
    with pytest.raises(TransferError, match="is denied"):
        _sftp.stat(_config.settings(), REMOTE)


def test_listdir_returns_sizes_and_mtimes(served):
    listing = _sftp.listdir(_config.settings(), REMOTE.parent)
    assert listing == {"x.h5": (len(b"private data"), TIMESTAMP)}
    assert served.listings[str(REMOTE.parent)] == 1


def test_listdir_of_a_missing_directory(sftp_server, sleeps):
    with pytest.raises(_sftp.NotOnServerError):
        _sftp.listdir(_config.settings(), REMOTE.parent)
    assert sleeps == []


def test_listdir_of_a_denied_directory(served):
    served.denied.add(str(REMOTE.parent))
    with pytest.raises(TransferError, match="is denied"):
        _sftp.listdir(_config.settings(), REMOTE.parent)


def test_listdir_leaves_out_directories(served, tmp_path):
    (tmp_path / "server" / Path(*REMOTE.parent.parts) / "sub").mkdir()
    assert set(_sftp.listdir(_config.settings(), REMOTE.parent)) == {"x.h5"}


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_listdir_describes_a_link_by_its_target(served, tmp_path):
    directory = tmp_path / "server" / Path(*REMOTE.parent.parts)
    os.symlink(directory / "x.h5", directory / "link.h5")
    os.symlink(directory / "gone.h5", directory / "broken.h5")
    listing = _sftp.listdir(_config.settings(), REMOTE.parent)
    assert listing["link.h5"] == listing["x.h5"] == (len(b"private data"), TIMESTAMP)
    assert "broken.h5" not in listing


BODY = bytes(range(256)) * 400  # 102400 bytes: three full 32 kB blocks and a part
CUTS = [0, 1, 32767, 32768, 32769, 65536, len(BODY) - 1, len(BODY)]


def serve(tmp_path, body, mtime=TIMESTAMP):
    """Put body on the server as REMOTE, with this mtime; return its path."""
    path = tmp_path / "server" / Path(*REMOTE.parts)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(body)
    os.utime(path, (mtime, mtime))
    return path


def hidden(directory):
    """Return the names of the partial and lock files below directory."""
    return sorted(
        p.name for p in directory.rglob(".*") if p.suffix in (".part", ".lock")
    )


@pytest.mark.parametrize("cut", CUTS)
def test_download_resumes_a_partial_file(sftp_server, tmp_path, home, cut):
    serve(tmp_path, BODY)
    target = home / "x.h5"
    _files.partial_path(target, len(BODY), TIMESTAMP).write_bytes(BODY[:cut])
    download(target)
    assert target.read_bytes() == BODY
    assert target.stat().st_mtime == TIMESTAMP
    assert hidden(home) == []
    reads = sftp_server.reads[str(REMOTE)]
    assert all(offset >= cut for offset, _ in reads)  # resumed, not restarted
    assert sum(length for _, length in reads) == len(BODY) - cut


@pytest.fixture
def cut_at(sftp_server, monkeypatch):
    """Cut the connection once REMOTE has been read, and saved, up to a byte.

    The server holds the request past the cut until the client has passed on
    every byte before it, so nothing is still in flight when the connection
    drops.
    """
    received = [0]
    arrived = threading.Condition()
    progress = _config.progress

    def spy(verb, name, total, done=0):
        report = progress(verb, name, total, done)

        def callback(count, total=None):
            report(count, total)
            with arrived:
                received[0] = count
                arrived.notify_all()

        return callback

    monkeypatch.setattr(_config, "progress", spy)

    def cut(byte):
        def wait(remote, offset):
            if remote == str(REMOTE) and offset >= byte and remote in sftp_server.cut:
                with arrived:
                    arrived.wait_for(lambda: received[0] >= byte, timeout=10)

        sftp_server.cut[str(REMOTE)] = byte
        sftp_server.on_read = wait

    return cut


def served_bytes(stub, start=0):
    """Return the offsets and the number of bytes of REMOTE read since start."""
    reads = stub.reads[str(REMOTE)][start:]
    return [offset for offset, _ in reads], sum(length for _, length in reads)


# At block boundaries: a block the connection cuts short is lost with it, as
# paramiko's read waits for the rest of the block.
@pytest.mark.parametrize("cut", [32768, 65536, 98304])
def test_cut_transfer_keeps_what_arrived_for_the_next_download(
    sftp_server, tmp_path, home, sleeps, cut_at, cut
):
    serve(tmp_path, BODY)
    cut_at(cut)
    target = home / "x.h5"
    target.write_bytes(b"previous")
    with pytest.raises(TransferError) as error:
        download(target, attempts=1)
    assert target.read_bytes() == b"previous"  # never a partial file
    partial = _files.partial_path(target, len(BODY), TIMESTAMP)
    assert partial.read_bytes() == BODY[:cut]
    assert f"{partial} is kept" in str(error.value)
    before = len(sftp_server.reads[str(REMOTE)])
    download(target)
    assert target.read_bytes() == BODY
    assert hidden(home) == []
    # Nothing before the cut is read again. The number of bytes read is not
    # checked: it varies between runs (3 of 100 on Python 3.14 read up to 36 kB
    # more), while the offsets and the result do not.
    offsets, _ = served_bytes(sftp_server, before)
    assert min(offsets) >= cut


def test_retried_attempt_resumes_where_the_last_one_stopped(
    sftp_server, tmp_path, home, sleeps, cut_at
):
    serve(tmp_path, BODY)
    cut_at(65536)
    download(home / "x.h5")
    assert (home / "x.h5").read_bytes() == BODY
    assert sleeps == [1.0]
    assert sftp_server.connections == 2
    assert served_bytes(sftp_server)[1] == len(BODY)  # no byte read twice


def test_partial_file_of_a_changed_server_file_is_discarded(
    sftp_server, tmp_path, home
):
    old = os.urandom(len(BODY))
    target = home / "x.h5"
    stale = _files.partial_path(target, len(old), TIMESTAMP - 10)
    stale.write_bytes(old[:50000])
    serve(tmp_path, BODY)  # same size, another mtime
    download(target)
    assert target.read_bytes() == BODY
    assert hidden(home) == []


def test_file_changed_during_the_transfer_is_not_mixed(
    sftp_server, tmp_path, home, sleeps
):
    path = serve(tmp_path, BODY)
    new = os.urandom(len(BODY))

    def overwrite(remote, offset):
        if offset >= 32768 and sftp_server.on_read is overwrite:
            sftp_server.on_read = None
            with open(path, "r+b") as file:  # in place: the open file sees it
                file.write(new)
            os.utime(path, (TIMESTAMP + 10, TIMESTAMP + 10))

    sftp_server.on_read = overwrite
    target = home / "x.h5"
    download(target)
    assert target.read_bytes() == new
    assert target.stat().st_mtime == TIMESTAMP + 10
    assert hidden(home) == []
    assert sleeps == [1.0]


def drop_from_fstat(monkeypatch, name):
    """Make the server's replies about an open file leave out one attribute."""
    stat = paramiko.SFTPFile.stat

    def without(self):
        attributes = stat(self)
        setattr(attributes, name, None)
        return attributes

    monkeypatch.setattr(paramiko.SFTPFile, "stat", without)


def test_server_without_mtimes_still_downloads(
    sftp_server, tmp_path, home, monkeypatch
):
    serve(tmp_path, BODY)
    drop_from_fstat(monkeypatch, "st_mtime")
    target = home / "x.h5"
    download(target)
    assert target.read_bytes() == BODY
    assert hidden(home) == []


def test_server_without_sizes_is_a_transfer_error_not_retried(
    sftp_server, tmp_path, home, monkeypatch, sleeps
):
    serve(tmp_path, BODY)
    drop_from_fstat(monkeypatch, "st_size")
    with pytest.raises(TransferError, match="no size"):
        download(home / "x.h5")
    assert sftp_server.connections == 1
    assert sleeps == []


def test_last_attempt_on_a_changed_file_promises_no_resume(sftp_server, tmp_path, home):
    path = serve(tmp_path, BODY)

    def overwrite(remote, offset):
        if offset >= 32768 and sftp_server.on_read is overwrite:
            sftp_server.on_read = None
            with open(path, "r+b") as file:
                file.write(os.urandom(len(BODY)))
            os.utime(path, (TIMESTAMP + 10, TIMESTAMP + 10))

    sftp_server.on_read = overwrite
    target = home / "x.h5"
    with pytest.raises(TransferError, match="changed on the server") as error:
        download(target, attempts=1)
    assert "is kept" not in str(error.value)
    assert hidden(home) == []


def test_interrupted_download_keeps_its_partial_file(
    sftp_server, tmp_path, home, monkeypatch
):
    serve(tmp_path, BODY)
    progress = _config.progress

    def interrupt_after_first_block(verb, name, total, done=0):
        def callback(received, total=None):
            if received > done:
                raise KeyboardInterrupt

        progress(verb, name, total, done)
        return callback

    monkeypatch.setattr(_config, "progress", interrupt_after_first_block)
    target = home / "x.h5"
    with pytest.raises(KeyboardInterrupt):
        download(target)
    assert not target.exists()
    (partial,) = home.glob(".x.h5.*.part")
    kept = partial.read_bytes()
    assert kept and BODY.startswith(kept)
    assert not _files.lock_path(target).exists()
    monkeypatch.setattr(_config, "progress", progress)
    before = len(sftp_server.reads[str(REMOTE)])
    download(target)
    assert target.read_bytes() == BODY
    assert min(served_bytes(sftp_server, before)[0]) >= len(kept)


def test_resumed_download_says_where_it_resumes(
    sftp_server, tmp_path, home, monkeypatch, capsys
):
    monkeypatch.setattr(_config, "_PROGRESS_SIZE", 1)
    body = os.urandom(3 * 1_000_000)
    serve(tmp_path, body)
    target = home / "x.h5"
    _files.partial_path(target, len(body), TIMESTAMP).write_bytes(body[:2_000_000])
    download(target)
    assert target.read_bytes() == body
    assert f"downloading {REMOTE} (3 MB), resuming from 2 MB" in capsys.readouterr().err


def test_download_by_another_process_is_refused_at_once(
    served, home, sleeps, other_process
):
    target = home / "x.h5"
    assert other_process(target) is not None
    with pytest.raises(_files.FileInUseError, match="another process"):
        download(target)
    assert sleeps == []
    assert not target.exists()
