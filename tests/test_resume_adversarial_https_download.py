"""Adversarial tests of resumed public (HTTPS) downloads.

A local server scripts each answer: its status, its headers (any of them
overridden or left out), a body independent of the headers, a cut after a
byte, and a stall before or inside the body. The tests check properties
only: the target ends byte-identical to the server file, never holds a
partial file, a partial file is always a true prefix of one server version,
and the number of requests stays bounded by the attempts.
"""

import datetime
import email.utils
import os
import random
import re
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler

import pytest
from _local_http import LocalHTTPServer
from conftest import write_config

import plasmasds_utility
from plasmasds_utility import TransferError, _config, _files, _https, client

BLOCK = _https._CHUNK
SIZE = 2 * BLOCK + 321
DATA = random.Random(1).randbytes(SIZE)
OTHER = random.Random(2).randbytes(SIZE)
MTIME = 1_600_000_000  # 2020, well before any Date the server sends
CUTS = [0, 1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1]


def http_date(timestamp):
    """Format a POSIX time as an HTTP date, also before 1970 on Windows.

    ``email.utils.formatdate`` uses ``time.gmtime``, which Windows refuses for
    such times.
    """
    moment = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    moment += datetime.timedelta(seconds=timestamp)
    return email.utils.format_datetime(moment, usegmt=True)


class Script:
    """The answers of the local server, one per GET; the last one repeats.

    An answer is a dict with ``data`` and ``mtime`` (the server file) and
    optionally: ``ranges`` (False: ignore Range), ``if_range`` (False: ignore
    If-Range), ``status`` (send this error status instead), ``status_416``
    (416 to any Range), ``headers`` (header values that replace the computed
    ones; None leaves the header out), ``body`` (bytes sent instead of the
    right ones), ``cut`` (stop after this byte of the file),
    ``stall`` (seconds before answering), ``stall_at`` (``(byte, seconds)``:
    pause inside the body) and ``date`` (the Date header as a POSIX time).
    Each request is logged with its Range, If-Range, status and bytes sent.
    """

    def __init__(self, port):
        self.port = port
        self.answers = []
        self.log = []

    def serve(self, *answers):
        self.answers = list(answers)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}/data/file.bin"

    def ranges(self):
        return [entry["range"] for entry in self.log]

    def statuses(self):
        return [entry["status"] for entry in self.log]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close after each answer: a cut ends in EOF

    def do_GET(self):
        script = self.server.script
        entry = {
            "range": self.headers.get("Range"),
            "if_range": self.headers.get("If-Range"),
            "status": None,
            "sent": 0,
        }
        script.log.append(entry)
        answers = script.answers
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        data, mtime = answer["data"], answer["mtime"]
        self.date = answer.get("date")
        time.sleep(answer.get("stall", 0))
        if "status" in answer:
            entry["status"] = answer["status"]
            self.send_error(answer["status"])
            return
        start = None
        asked = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
        if asked and answer.get("ranges", True):
            if_range = self.headers.get("If-Range")
            if (
                if_range is None
                or not answer.get("if_range", True)
                or if_range == http_date(mtime)
            ):
                if answer.get("status_416") or int(asked[1]) >= len(data):
                    entry["status"] = 416
                    self.send_error(416)  # an HTML body, no Content-Range
                    return
                start = int(asked[1])
        headers = {}
        if start is None:
            status, start = 200, 0
        else:
            status = 206
            headers["Content-Range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = answer.get("body", data[start:])
        headers["Content-Length"] = str(len(body))
        headers["Last-Modified"] = http_date(mtime)
        headers.update(answer.get("headers", {}))
        entry["status"] = status
        self.send_response(status)
        for name, value in headers.items():
            if value is not None:
                self.send_header(name, value)
        self.end_headers()
        if "cut" in answer:
            body = body[: max(0, answer["cut"] - start)]
        pause_at, seconds = answer.get("stall_at", (None, 0))
        try:
            if pause_at is not None and pause_at < len(body):
                self.wfile.write(body[:pause_at])
                self.wfile.flush()
                entry["sent"] = pause_at
                time.sleep(seconds)
                self.wfile.write(body[pause_at:])
            else:
                self.wfile.write(body)
            entry["sent"] = len(body)
        except OSError:
            pass  # the client gave up

    def date_time_string(self, timestamp=None):
        if getattr(self, "date", None) is not None:
            return http_date(self.date)
        return super().date_time_string(timestamp)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    for variable in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.daemon_threads = True
    httpd.block_on_close = False
    httpd.script = Script(httpd.server_address[1])
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    yield httpd.script
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(_https, "time", types.SimpleNamespace(sleep=lambda s: None))


def file(data=DATA, mtime=MTIME, **options):
    return {"data": data, "mtime": mtime, **options}


def seed(target, data, offset, mtime=MTIME):
    path = _files.partial_path(target, len(data), mtime)
    path.write_bytes(data[:offset])
    return path


def dot_files(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.startswith("."))


def assert_partials_are_prefixes(directory, *versions):
    """Every partial file holds a prefix of the server version in its name."""
    for path in directory.iterdir():
        if not path.name.endswith(".part"):
            continue
        content = path.read_bytes()
        assert any(
            path.name == _files.partial_path(directory / "file.bin", len(d), m).name
            and d.startswith(content)
            for d, m in versions
        ), f"{path.name} is not a prefix of a server version"


# Cut at any byte, then resume.


@pytest.mark.parametrize("cut", CUTS)
def test_cut_resumed_by_the_next_attempt_is_identical(server, home, cut):
    server.serve(file(cut=cut), file())
    target = home / "file.bin"
    _https.download(server.url, target, attempts=2)
    assert target.read_bytes() == DATA
    assert target.stat().st_mtime == MTIME
    assert dot_files(home) == []
    # Nothing that arrived is asked for again.
    assert server.ranges()[1] == (f"bytes={cut}-" if cut else None)


@pytest.mark.parametrize("cut", CUTS)
def test_cut_resumed_by_the_next_call_is_identical(server, home, cut):
    server.serve(file(cut=cut), file())
    target = home / "file.bin"
    target.write_bytes(b"previous copy")
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == b"previous copy"
    assert_partials_are_prefixes(home, (DATA, MTIME))
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert dot_files(home) == []


@pytest.mark.parametrize("seed_value", range(8))
def test_random_chains_of_cuts_end_identical(server, home, seed_value):
    rng = random.Random(seed_value)
    points = sorted(rng.sample(range(1, SIZE), 4))
    server.serve(*[file(cut=p) for p in points], file())
    target = home / "file.bin"
    for _ in points:
        with pytest.raises(TransferError):
            _https.download(server.url, target, attempts=1)
        assert_partials_are_prefixes(home, (DATA, MTIME))
        assert not target.exists()
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    # Each request starts where the bytes on disk end, so no byte arrives twice.
    assert sum(entry["sent"] for entry in server.log) == SIZE


def test_read_timeout_inside_the_body_resumes(server, home):
    server.serve(file(stall_at=(BLOCK + 7, 3.0)), file())
    target = home / "file.bin"
    _https.download(server.url, target, timeout=0.5, attempts=2)
    assert target.read_bytes() == DATA
    assert server.ranges()[1] is not None


# The server file changes between attempts.

CHANGED = {
    "same size, newer": (OTHER, MTIME + 1),
    "same size, older": (OTHER, MTIME - 3600),
    "longer": (OTHER + b"tail", MTIME + 60),
    "shorter": (OTHER[: BLOCK // 2], MTIME + 60),
    "same bytes, newer": (DATA, MTIME + 60),
}


@pytest.mark.parametrize("change", CHANGED)
@pytest.mark.parametrize("cut", [1, BLOCK, SIZE - 1])
@pytest.mark.parametrize("if_range", [True, False], ids=["if-range", "no-if-range"])
def test_change_between_attempts_restarts_cleanly(server, home, change, cut, if_range):
    data, mtime = CHANGED[change]
    server.serve(file(cut=cut), file(data, mtime, if_range=if_range))
    target = home / "file.bin"
    _https.download(server.url, target, attempts=3)
    assert target.read_bytes() == data
    assert target.stat().st_mtime == mtime
    assert dot_files(home) == []


@pytest.mark.parametrize("cut", [1, BLOCK + 1])
def test_change_then_cut_keeps_only_a_prefix_of_the_new_version(server, home, cut):
    server.serve(file(cut=BLOCK), file(OTHER, MTIME + 60, cut=cut))
    target = home / "file.bin"
    for _ in range(2):
        with pytest.raises(TransferError):
            _https.download(server.url, target, attempts=1)
    assert_partials_are_prefixes(home, (OTHER, MTIME + 60))
    server.serve(file(OTHER, MTIME + 60))
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == OTHER


# A server that ignores Range.


@pytest.mark.parametrize("offset", [1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1, SIZE])
def test_200_to_a_ranged_request_is_never_appended(server, home, offset):
    server.serve(file(ranges=False))
    target = home / "file.bin"
    seed(target, DATA, offset)  # the right bytes: appending would double them
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert server.statuses() == [200]


@pytest.mark.parametrize("cut", [None, BLOCK], ids=["whole", "cut"])
@pytest.mark.parametrize("planted", [1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1, SIZE])
def test_200_never_appends_to_a_partial_another_writer_creates(
    server, home, monkeypatch, planted, cut
):
    # Another writer, not kept out by the lock, creates the partial file of the
    # same version between its removal and its opening.
    server.serve(file() if cut is None else file(cut=cut), file())
    target = home / "file.bin"
    open_partial = _files._open_partial

    def plant_then_open(path, size):
        if not path.exists():
            path.write_bytes(DATA[:planted])
        return open_partial(path, size)

    monkeypatch.setattr(_files, "_open_partial", plant_then_open)
    try:
        _https.download(server.url, target, attempts=1)
    except TransferError:
        pass
    assert not target.exists() or target.read_bytes() == DATA
    assert_partials_are_prefixes(home, (DATA, MTIME))
    monkeypatch.setattr(_files, "_open_partial", open_partial)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


@pytest.mark.parametrize("offset", [0, 1, BLOCK, SIZE - 1])
def test_200_holding_only_a_range_is_never_installed(server, home, offset):
    # A broken proxy answers 200 with the Content-Range and body of a 206.
    tail = file(
        headers={"Content-Range": f"bytes {BLOCK}-{SIZE - 1}/{SIZE}"},
        body=DATA[BLOCK:],
        ranges=False,
    )
    server.serve(tail)
    target = home / "file.bin"
    if offset:
        seed(target, DATA, offset)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=2)
    assert not target.exists()
    assert_partials_are_prefixes(home, (DATA, MTIME))
    server.serve(file())
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


def test_200_with_a_content_range_of_the_whole_file_is_installed(server, home):
    # Content-Range has no meaning on a 200 (RFC 9110, 14.4); one that names the
    # whole file must not fail the download.
    server.serve(file(headers={"Content-Range": f"bytes 0-{SIZE - 1}/{SIZE}"}))
    target = home / "file.bin"
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


def test_server_ignoring_range_and_cutting_every_answer_never_mixes(server, home):
    cuts = [BLOCK + 5, 10, BLOCK * 2, 3]
    server.serve(*[file(ranges=False, cut=c) for c in cuts], file(ranges=False))
    target = home / "file.bin"
    for cut in cuts:
        with pytest.raises(TransferError):
            _https.download(server.url, target, attempts=1)
        partial = _files.partial_path(target, SIZE, MTIME)
        # A 200 writes from zero: the partial file holds exactly this answer.
        assert partial.read_bytes() == DATA[:cut]
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


# A 206 that does not fit the partial file.


def bad_206(offset):
    return {
        "start later": {"Content-Range": f"bytes {offset + 1}-{SIZE - 1}/{SIZE}"},
        "start earlier": {"Content-Range": f"bytes {offset - 1}-{SIZE - 1}/{SIZE}"},
        "end past total": {"Content-Range": f"bytes {offset}-{SIZE}/{SIZE}"},
        "end before start": {"Content-Range": f"bytes {offset}-{offset - 1}/{SIZE}"},
        "total larger": {"Content-Range": f"bytes {offset}-{SIZE - 1}/{SIZE + 1}"},
        "total smaller": {"Content-Range": f"bytes {offset}-{SIZE - 2}/{SIZE - 1}"},
        "total unknown": {"Content-Range": f"bytes {offset}-{SIZE - 1}/*"},
        "no content range": {"Content-Range": None},
        "no last modified": {"Last-Modified": None},
        "last modified a second later": {"Last-Modified": http_date(MTIME + 1)},
        "gzip": {"Content-Encoding": "gzip"},
        "length too long": {"Content-Length": str(SIZE - offset + 1)},
    }


@pytest.mark.parametrize("kind", bad_206(BLOCK))
def test_206_that_does_not_fit_never_mixes(server, home, kind):
    headers = bad_206(BLOCK)[kind]
    server.serve(file(headers=headers), file())
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    _https.download(server.url, target, attempts=2)
    assert target.read_bytes() == DATA
    assert dot_files(home) == []


@pytest.mark.parametrize("kind", bad_206(BLOCK))
def test_206_that_does_not_fit_on_the_last_attempt_keeps_no_wrong_bytes(
    server, home, kind
):
    server.serve(file(headers=bad_206(BLOCK)[kind]))
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert not target.exists()
    assert_partials_are_prefixes(home, (DATA, MTIME))


@pytest.mark.parametrize(
    "extra", [b"x", b"x" * (BLOCK + 3)], ids=["1 byte", "a block and 3 bytes"]
)
def test_206_body_longer_than_its_range_writes_nothing_past_it(server, home, extra):
    # No Content-Length, so the body runs to EOF, past the range it announced.
    last = SIZE - 2
    answer = file(
        headers={
            "Content-Range": f"bytes {BLOCK}-{last}/{SIZE}",
            "Content-Length": None,
        },
        body=DATA[BLOCK : last + 1] + extra,
    )
    server.serve(answer)
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert not target.exists()
    assert_partials_are_prefixes(home, (DATA, MTIME))
    server.serve(file())
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


@pytest.mark.parametrize("extra", [1, BLOCK + 3])
def test_wrong_206_body_longer_than_its_range_keeps_no_wrong_bytes(server, home, extra):
    last = SIZE - 2
    answer = file(
        headers={
            "Content-Range": f"bytes {BLOCK}-{last}/{SIZE}",
            "Content-Length": None,
        },
        body=OTHER[BLOCK : last + 1] + b"x" * extra,
    )
    server.serve(answer)
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert not target.exists()
    assert_partials_are_prefixes(home, (DATA, MTIME))


@pytest.mark.parametrize("short", [1, BLOCK, SIZE - BLOCK - 1])
def test_206_body_shorter_than_its_range_is_continued(server, home, short):
    answer = file(headers={"Content-Length": None}, cut=SIZE - short)
    server.serve(answer, file())
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert_partials_are_prefixes(home, (DATA, MTIME))
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


def test_206_to_a_request_without_range_is_not_installed(server, home):
    # A 206 for bytes 5- to a plain GET: installing it would lose 5 bytes.
    answer = file(
        ranges=False,
        headers={"Content-Range": f"bytes 5-{SIZE - 1}/{SIZE}"},
        body=DATA[5:],
    )
    server.serve(answer)

    class Forced(_Handler):
        def send_response(self, code, message=None):
            super().send_response(206 if code == 200 else code, message)

    target = home / "file.bin"
    server_handler = _Handler.send_response
    try:
        _Handler.send_response = Forced.send_response
        with pytest.raises(TransferError):
            _https.download(server.url, target, attempts=2)
    finally:
        _Handler.send_response = server_handler
    assert not target.exists()


# 416, encodings, fresh dates, missing headers.


@pytest.mark.parametrize("offset", [1, BLOCK, SIZE - 1, SIZE])
def test_416_without_content_range_restarts_from_zero(server, home, offset):
    server.serve(file(status_416=True))
    target = home / "file.bin"
    seed(target, OTHER, offset)  # wrong bytes: a restart must not keep them
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert server.statuses() == [416, 200]
    assert server.ranges()[1] is None


def test_416_to_every_range_and_cut_answers_stay_bounded(server, home):
    server.serve(file(status_416=True, cut=BLOCK))
    target = home / "file.bin"
    attempts = 4
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=attempts)
    # One request per attempt, and the one unranged retry after a 416.
    assert len(server.log) <= 2 * attempts
    assert not target.exists()


UNRESUMABLE = {
    "gzip": {"headers": {"Content-Encoding": "gzip"}},
    "Date equal to Last-Modified": {"date": MTIME},
    "Last-Modified after Date": {"date": MTIME - 60},
    "no Content-Length": {"headers": {"Content-Length": None}},
    "no Last-Modified": {"headers": {"Last-Modified": None}},
    "malformed Last-Modified": {"headers": {"Last-Modified": "yesterday"}},
}


# A body without Content-Length ends when the server closes the connection
# (HTTP/1.0), so a cut cannot be told from the end of the file.
CUT_UNDETECTABLE = pytest.mark.xfail(
    reason="a close-delimited body cut short looks complete", strict=True
)


@pytest.mark.parametrize(
    "kind",
    [
        pytest.param(kind, marks=CUT_UNDETECTABLE)
        if kind == "no Content-Length"
        else kind
        for kind in UNRESUMABLE
    ],
)
@pytest.mark.parametrize("cut", [1, BLOCK])
def test_answer_that_cannot_resume_is_atomic_and_restarts(server, home, kind, cut):
    options = UNRESUMABLE[kind]
    server.serve(file(cut=cut, **options), file(**options))
    target = home / "file.bin"
    target.write_bytes(b"previous copy")
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == b"previous copy"
    assert dot_files(home) == []
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, None]


@pytest.mark.parametrize("kind", UNRESUMABLE)
def test_answer_that_cannot_resume_removes_a_stale_partial_file(server, home, kind):
    server.serve(file(OTHER, MTIME + 60, **UNRESUMABLE[kind]))
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == OTHER
    assert dot_files(home) == []


# Full-size partial files.


def test_full_partial_of_a_changed_file_gives_the_new_file(server, home):
    server.serve(file(OTHER, MTIME + 60))
    target = home / "file.bin"
    seed(target, DATA, SIZE)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == OTHER
    assert target.stat().st_mtime == MTIME + 60


def test_full_partial_whose_last_byte_is_cut_still_installs_the_file(server, home):
    server.serve(file(cut=0))
    target = home / "file.bin"
    seed(target, DATA, SIZE)
    try:
        _https.download(server.url, target, attempts=1)
    except TransferError:
        pass
    # Either outcome is fine, but never a wrong or partial target.
    assert not target.exists() or target.read_bytes() == DATA
    assert_partials_are_prefixes(home, (DATA, MTIME))


# Server versions with unusual dates and sizes.


@pytest.mark.parametrize("mtime", [0, -60, -86400 * 365])
def test_file_dated_at_or_before_1970_downloads_after_a_cut(server, home, mtime):
    server.serve(file(mtime=mtime, cut=BLOCK), file(mtime=mtime))
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert dot_files(home) == []


def test_file_dated_before_1970_recovers_on_a_later_call(server, home):
    server.serve(file(mtime=-60, cut=BLOCK), file(mtime=-60))
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    try:
        _https.download(server.url, target, attempts=1)
    except Exception:  # noqa: BLE001, S110
        pass
    # Whatever the second call did, the target is never wrong, and the third
    # call does not fail the same way.
    assert not target.exists() or target.read_bytes() == DATA
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


@pytest.mark.parametrize("mtime", [-60])
def test_file_dated_before_1970_leaves_no_partial_file_for_cleanup(server, home, mtime):
    server.serve(file(mtime=mtime, cut=BLOCK))
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    kept = [name for name in dot_files(home) if name.endswith(".part")]
    found = [p.name for p in _files.partial_files(target)]
    # A partial file kept must be one that the cleanup functions see.
    assert kept == found


def test_empty_server_file(server, home):
    server.serve(file(b""))
    target = home / "file.bin"
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == b""
    assert dot_files(home) == []


@pytest.mark.parametrize("length", ["-5", "abc", "1e3"])
def test_malformed_content_length_is_a_transfer_error_or_succeeds(server, home, length):
    server.serve(file(headers={"Content-Length": length}))
    target = home / "file.bin"
    try:
        _https.download(server.url, target, attempts=1)
    except TransferError:
        assert not target.exists()
    else:
        assert target.read_bytes() == DATA
    assert not any(name.endswith(".part") for name in dot_files(home))


def test_planted_partial_with_an_absurd_date_does_not_break_downloads(server, home):
    server.serve(file())
    target = home / "file.bin"
    (home / f".file.bin.{SIZE}-{10**20}.part").write_bytes(DATA[:5])
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA


# Failures before any body: the partial file is kept and named.


@pytest.mark.parametrize("status", [500, 503])
def test_server_errors_on_every_attempt_keep_and_name_the_partial(server, home, status):
    server.serve(file(status=status))
    target = home / "file.bin"
    partial = seed(target, DATA, BLOCK)
    attempts = 3
    with pytest.raises(TransferError) as error:
        _https.download(server.url, target, attempts=attempts)
    assert len(server.log) == attempts
    assert partial.read_bytes() == DATA[:BLOCK]
    assert str(partial) in str(error.value)
    server.serve(file())
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert server.log[-1]["range"] == f"bytes={BLOCK}-"


def test_refused_connection_keeps_and_names_the_partial(home):
    target = home / "file.bin"
    partial = seed(target, DATA, BLOCK)
    with pytest.raises(TransferError) as error:
        _https.download("http://127.0.0.1:1/data/file.bin", target, attempts=2)
    assert partial.read_bytes() == DATA[:BLOCK]
    assert str(partial) in str(error.value)


@pytest.mark.parametrize("attempts", [1, 2, 5])
def test_retries_are_bounded_when_every_206_is_wrong(server, home, attempts):
    bad = {"Content-Range": f"bytes 0-{SIZE - 1}/{SIZE}"}
    server.serve(file(headers=bad, cut=BLOCK))
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=attempts)
    assert len(server.log) <= 2 * attempts
    assert not target.exists()
    assert_partials_are_prefixes(home, (DATA, MTIME))


# Interrupts and progress.


def test_keyboard_interrupt_while_resuming_keeps_a_longer_prefix(
    server, home, monkeypatch
):
    server.serve(file())
    target = home / "file.bin"
    partial = seed(target, DATA, 7)
    real = _files._LocalFile.write
    calls = []

    def write(self, data):
        calls.append(len(data))
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(self, data)

    with monkeypatch.context() as patch:
        patch.setattr(_files._LocalFile, "write", write)
        with pytest.raises(KeyboardInterrupt):
            _https.download(server.url, target)
    assert not target.exists()
    kept = partial.read_bytes()
    assert len(kept) > 7
    assert DATA.startswith(kept)
    assert not _files.lock_path(target).exists() or not os.path.getsize(
        _files.lock_path(target)
    )
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert server.log[-1]["range"] == f"bytes={len(kept)}-"


@pytest.mark.parametrize("offset", [1, BLOCK, SIZE - 1])
def test_progress_starts_at_the_resumed_offset(server, home, monkeypatch, offset):
    server.serve(file())
    target = home / "file.bin"
    seed(target, DATA, offset)
    started, reports = [], []
    real = _config.progress

    def progress(verb, name, total, done=0):
        started.append((total, done))
        report = real(verb, name, total, done)

        def callback(now, *rest):
            reports.append(now)
            return report(now, *rest)

        return callback

    monkeypatch.setattr(_config, "progress", progress)
    _https.download(server.url, target, attempts=1)
    assert started == [(SIZE, offset)]
    assert reports and reports[-1] == SIZE
    assert all(r >= offset for r in reports)
    assert reports == sorted(reports)


# Two processes, and cleanup while a download runs.

CHILD = """
import sys
from pathlib import Path
from plasmasds_utility import _https, _files
try:
    _https.download(sys.argv[1], Path(sys.argv[2]), attempts=1)
except _files.FileInUseError:
    print("in use", flush=True)
    sys.exit(3)
print("done", flush=True)
"""


def test_second_process_is_refused_and_target_is_never_corrupt(server, home):
    server.serve(file(stall_at=(BLOCK, 2.0)))
    target = home / "file.bin"
    first = subprocess.Popen(
        [sys.executable, "-c", CHILD, server.url, str(target)],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not server.log and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.log, "the first process sent no request"
        second = subprocess.run(
            [sys.executable, "-c", CHILD, server.url, str(target)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert second.returncode == 3, second.stderr
        assert "in use" in second.stdout
        assert not target.exists() or target.read_bytes() == DATA
        assert first.wait(timeout=30) == 0
    finally:
        first.kill()
        first.wait()
    assert target.read_bytes() == DATA
    assert len(server.log) == 1  # the refused process sent no request


@pytest.mark.parametrize("resumable", [True, False], ids=["partial", "no-length"])
def test_cleanup_during_a_download_does_not_break_it(server, home, resumable):
    options = {} if resumable else {"headers": {"Content-Length": None}}
    server.serve(file(stall_at=(BLOCK, 1.0), **options))
    target = home / "file.bin"
    outcome = []

    def run():
        try:
            _https.download(server.url, target, attempts=1)
            outcome.append("ok")
        except BaseException as error:  # noqa: BLE001
            outcome.append(error)

    thread = threading.Thread(target=run)
    thread.start()
    deadline = time.monotonic() + 5
    while not server.log and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    _files.remove_leftovers(home)
    thread.join(timeout=30)
    assert outcome == ["ok"]
    assert target.read_bytes() == DATA


# check_connection still works against a server that sends ranges.


def test_check_connection_over_https(server, home, capsys, monkeypatch):
    text = client._CONNECTION_TEXT
    server.serve(file(text, MTIME))
    write_config(public_url=f"http://127.0.0.1:{server.port}/~data")
    monkeypatch.setenv("PLASMASDS_SERVER_ACCESS", "public")
    plasmasds_utility.check_connection()
    out = capsys.readouterr().out
    assert "public data (HTTPS): ok" in out
    assert len(server.log) == 1
