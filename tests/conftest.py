"""Fixtures shared by all tests.

pytest loads a file named exactly ``conftest.py`` automatically and makes its fixtures
available to every test in this folder, so this file must keep its name.

The ``home`` fixture is ``autouse``: it runs for every test, even those that do not ask
for it, and keeps the whole suite away from the real home, config and log folders.
The ``http_server`` fixture is a local web server whose answers each test scripts, and
``sftp_server`` a local SFTP server configured as the private data server.
"""

import collections
import faulthandler
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler

import paramiko
import pytest
from _local_http import LocalHTTPServer
from _sftp_server import StubSFTPServer

from plasmasds_utility import _config, _sftp, client


class FakeServer:
    """Script the answers of a local HTTP server and count the requests it gets.

    ``serve(path, *responses)`` sets the answers for a path, one per request; the
    last one repeats. A response is a dict with ``body`` (bytes), and optionally
    ``status`` (default 200), ``last_modified`` (header value), ``length`` (the
    Content-Length to claim, default the body length) and ``stall`` (seconds to
    wait before answering). Unknown paths answer 404. HEAD requests get the same
    headers without the body, do not consume an answer, and are counted under
    ``"HEAD <path>"``.
    """

    def __init__(self, port):
        self.port = port
        self.routes = {}
        self.requests = collections.Counter()

    def serve(self, path, *responses):
        self.routes[path] = list(responses)

    def url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"


class _Handler(BaseHTTPRequestHandler):
    # HTTP/1.0 closes the connection after each answer, so a truncated body ends
    # in end-of-file instead of waiting for the rest until the timeout.
    protocol_version = "HTTP/1.0"

    def do_GET(self):
        self._answer(body=True)

    def do_HEAD(self):
        self._answer(body=False)

    def _answer(self, body):
        fake = self.server.fake
        key = self.path if body else f"HEAD {self.path}"
        fake.requests[key] += 1
        responses = fake.routes.get(self.path)
        if not responses:
            self.send_error(404)
            return
        if body:
            response = responses.pop(0) if len(responses) > 1 else responses[0]
        else:
            response = responses[0]  # HEAD does not consume a scripted answer
        time.sleep(response.get("stall", 0))
        status = response.get("status", 200)
        if status != 200:
            self.send_error(status)
            return
        data = response["body"]
        self.send_response(200)
        self.send_header("Content-Length", str(response.get("length", len(data))))
        if response.get("last_modified"):
            self.send_header("Last-Modified", response["last_modified"])
        self.end_headers()
        if body:
            self.wfile.write(data)

    def log_message(self, format, *args):
        pass  # keep the test output clean


@pytest.fixture
def http_server(monkeypatch):
    """A local HTTP server on 127.0.0.1, scripted through FakeServer."""
    for variable in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    server = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    server.fake = FakeServer(server.server_address[1])
    # A short poll interval keeps shutdown() at teardown fast.
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    yield server.fake
    server.shutdown()
    server.server_close()


HUNG_TEST = 120  # seconds; the whole suite takes about 90
HUNG_SUITE = 600  # seconds; before the 12-minute CI step limit, which may not hold
SLOW_TEST = 5  # seconds; a test this slow is named on the terminal at once


_terminal = []  # a copy of the terminal's descriptor, which capturing leaves alone


def _say(text):
    if _terminal:
        _terminal[0].write(text)
        _terminal[0].flush()


def _end_hung_suite():
    _say(f"\nthe test suite ran past {HUNG_SUITE} s; stacks:\n")
    if _terminal:
        faulthandler.dump_traceback(file=_terminal[0])
    os._exit(1)


@pytest.hookimpl(trylast=True)
def pytest_configure(config):
    reporter = config.pluginmanager.getplugin("terminalreporter")
    if reporter is not None:
        _terminal.append(os.fdopen(os.dup(reporter._tw._file.fileno()), "w"))
        watchdog = threading.Timer(HUNG_SUITE, _end_hung_suite)
        watchdog.daemon = True
        watchdog.start()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """Dump every thread's stack and exit if one test runs past HUNG_TEST.

    Covers its fixtures' setup and teardown too, and names a test slower than
    SLOW_TEST at once. A CI job that hits its time limit keeps no log, so a
    hang would otherwise leave nothing to go on.
    """
    if not _terminal:
        return (yield)
    faulthandler.dump_traceback_later(HUNG_TEST, exit=True, file=_terminal[0])
    start = time.monotonic()
    try:
        return (yield)
    finally:
        faulthandler.cancel_dump_traceback_later()
        took = time.monotonic() - start
        if took > SLOW_TEST:
            _say(f"\nslow test: {item.nodeid} took {took:.1f} s\n")


ENV_VARIABLES = (
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_STATE_HOME",
    "PLASMASDS_DATA_DIR",
    "PLASMASDS_SERVER_ACCESS",
    "PLASMASDS_QUIET",
    "NO_COLOR",  # the colour tests set it themselves
    "CI",  # set in GitHub Actions, where it would make server access public
    "SSH_AUTH_SOCK",  # never use the real SSH agent
)


class FakeAgent:
    """Stands in for paramiko's SSH agent client; holds the keys in ``keys``."""

    keys = []

    def get_keys(self):
        return tuple(self.keys)

    def close(self):
        pass


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Point every location the package may touch into a temporary home directory."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(home / "AppData" / "Local"))
    for variable in ENV_VARIABLES:
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setattr(_config, "_settings", None)
    monkeypatch.setattr(client, "_fallbacks", {})
    monkeypatch.setattr(client, "_noticed", False)
    # Never use a real SSH agent: unsetting SSH_AUTH_SOCK is not enough on Windows,
    # where paramiko asks Pageant or the OpenSSH agent pipe directly.
    monkeypatch.setattr(paramiko.client, "Agent", FakeAgent)
    monkeypatch.setattr(FakeAgent, "keys", [])
    yield home
    _sftp.close_all()
    # Close the log file, or Windows cannot delete the temporary directory.
    _config._stop_logging()


@pytest.fixture(scope="session")
def ssh_keys():
    """An RSA host key for the server and an RSA key for the client.

    Generated once per test run, because generating keys is slow; paramiko cannot
    generate ED25519 keys, and the shipped ED25519 key is tested on its own.
    """
    return paramiko.RSAKey.generate(2048), paramiko.RSAKey.generate(2048)


def write_config(**settings):
    """Write the user configuration file with these settings."""
    path = _config.config_dir() / _config.CONFIG_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(settings), encoding="utf-8")
    _config._settings = None


@pytest.fixture
def sftp_server(tmp_path, home, ssh_keys):
    """A local SFTP server, configured as the private data server.

    It serves ``tmp_path / "server"`` as the SSH user's home; the client key is in
    ``home/.ssh/test_key`` and saved as the SSH key, and the server's host key is
    the only trusted one.
    """
    host_key, client_key = ssh_keys
    root = tmp_path / "server"
    root.mkdir()
    stub = StubSFTPServer(root, host_key, client_key)
    key_file = home / ".ssh" / "test_key"
    key_file.parent.mkdir()
    client_key.write_private_key_file(str(key_file))
    write_config(
        host="127.0.0.1",
        port=stub.port,
        host_keys=[f"{host_key.get_name()} {host_key.get_base64()}"],
        ssh_key=str(key_file),
    )
    stub.key_file = key_file
    yield stub
    _sftp.close_all()
    stub.close()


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
