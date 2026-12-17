"""Resumed public (HTTPS) downloads, against a local server that honours Range.

The server answers like Apache: ``Range: bytes=N-`` gets 206 with the rest of the
file, a date in If-Range that is not the file's Last-Modified gets 200 with the
whole file, and N at or past the end gets 416 without Content-Range. Each answer
can be cut at a byte of the file, ignore Range or If-Range, or send other headers.
"""

import email.utils
import logging
import random
import re
import threading
import time
import types
from http.server import BaseHTTPRequestHandler

import pytest
from _local_http import LocalHTTPServer

from plasmasds_utility import PathError, TransferError, _config, _files, _https

BLOCK = _https._CHUNK
SIZE = 2 * BLOCK + 123
DATA = random.Random(22).randbytes(SIZE)
OTHER = random.Random(55).randbytes(SIZE)
MTIME = 1519422481  # 2018, long before any Date the server sends
CUTS = [1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1]


class RangeServer:
    """Script the answers of a local server for one path, one answer per GET.

    ``serve(*answers)`` sets them; the last one repeats. An answer is a dict with
    ``data`` and ``mtime`` (the file), and optionally ``cut`` (stop after this
    byte of the file and close), ``ranges=False`` (ignore Range), ``if_range=False``
    (ignore If-Range), ``status_416=True`` (416 to any Range), ``encoding``
    (Content-Encoding), ``content_range`` (sent instead of the right one),
    ``length=False`` or ``last_modified=False`` (leave out the header) and
    ``date`` (the Date header, as a POSIX time; default now), and ``stall``
    (seconds to wait before answering). Each
    request is logged as a dict with its ``range``, ``status`` and ``sent`` bytes.
    """

    path = "/data/file.bin"

    def __init__(self, port):
        self.port = port
        self.answers = []
        self.log = []

    def serve(self, *answers):
        self.answers = list(answers)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}{self.path}"

    def ranges(self):
        return [entry["range"] for entry in self.log]


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"  # close after each answer, so a cut ends in EOF

    def do_GET(self):
        fake = self.server.fake
        entry = {"range": self.headers.get("Range"), "status": None, "sent": 0}
        fake.log.append(entry)
        answers = fake.answers
        answer = answers.pop(0) if len(answers) > 1 else answers[0]
        data, mtime = answer["data"], answer["mtime"]
        self.date = answer.get("date")
        time.sleep(answer.get("stall", 0))
        start = None
        asked = re.fullmatch(r"bytes=(\d+)-", self.headers.get("Range") or "")
        if asked and answer.get("ranges", True):
            if_range = self.headers.get("If-Range")
            if (
                if_range is None
                or not answer.get("if_range", True)
                or if_range == email.utils.formatdate(mtime, usegmt=True)
            ):
                if answer.get("status_416") or int(asked[1]) >= len(data):
                    entry["status"] = 416
                    self.send_error(416)  # an HTML body, no Content-Range
                    return
                start = int(asked[1])
        if start is None:
            entry["status"] = 200
            self.send_response(200)
            start = 0
        else:
            entry["status"] = 206
            self.send_response(206)
            self.send_header(
                "Content-Range",
                answer.get(
                    "content_range", f"bytes {start}-{len(data) - 1}/{len(data)}"
                ),
            )
        body = data[start:]
        if answer.get("length", True):
            self.send_header("Content-Length", str(len(body)))
        if answer.get("last_modified", True):
            self.send_header(
                "Last-Modified", email.utils.formatdate(mtime, usegmt=True)
            )
        if answer.get("encoding"):
            self.send_header("Content-Encoding", answer["encoding"])
        self.end_headers()
        if "cut" in answer:
            body = body[: max(0, answer["cut"] - start)]
        self.wfile.write(body)
        entry["sent"] = len(body)

    def date_time_string(self, timestamp=None):
        """Send the scripted Date, if there is one."""
        if getattr(self, "date", None) is not None:
            return email.utils.formatdate(self.date, usegmt=True)
        return super().date_time_string(timestamp)

    def log_message(self, format, *args):
        pass


@pytest.fixture
def server(monkeypatch):
    for variable in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY"):
        monkeypatch.delenv(variable, raising=False)
    httpd = LocalHTTPServer(("127.0.0.1", 0), _Handler)
    httpd.fake = RangeServer(httpd.server_address[1])
    thread = threading.Thread(
        target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True
    )
    thread.start()
    yield httpd.fake
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(_https, "time", types.SimpleNamespace(sleep=lambda s: None))


def file(data=DATA, mtime=MTIME, **options):
    return {"data": data, "mtime": mtime, **options}


def seed(target, data, offset, mtime=MTIME):
    """Leave a partial file with the first offset bytes of data, as a cut would."""
    path = _files.partial_path(target, len(data), mtime)
    path.write_bytes(data[:offset])
    return path


def dot_files(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.startswith("."))


@pytest.mark.parametrize("cut", CUTS)
def test_cut_download_resumes_to_the_server_file(server, home, cut):
    server.serve(file(cut=cut), file())
    target = home / "file.bin"
    target.write_bytes(b"old copy")
    with pytest.raises(TransferError, match="partial file .* is kept") as error:
        _https.download(server.url, target, attempts=1)
    partial = _files.partial_path(target, SIZE, MTIME)
    assert str(partial) in str(error.value)
    assert target.read_bytes() == b"old copy"  # never a partial file
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert target.stat().st_mtime == MTIME
    assert server.ranges() == [None, f"bytes={cut}-"]
    assert dot_files(home) == []


@pytest.mark.parametrize("cut", CUTS)
def test_retries_send_each_byte_once(server, home, cut):
    server.serve(file(cut=cut), file())
    target = _https.download(server.url, home / "file.bin")
    assert target.read_bytes() == DATA
    assert sum(entry["sent"] for entry in server.log) == SIZE


def test_cut_before_any_byte_keeps_no_partial_file(server, home):
    server.serve(file(cut=0), file())
    target = home / "file.bin"
    with pytest.raises(TransferError) as error:
        _https.download(server.url, target, attempts=1)
    assert "is kept" not in str(error.value)
    assert dot_files(home) == []
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, None]


@pytest.mark.parametrize("offset", [1, BLOCK - 1, BLOCK, BLOCK + 1, SIZE - 1, SIZE])
def test_partial_file_of_any_length_is_continued(server, home, offset):
    server.serve(file())
    target = home / "file.bin"
    seed(target, DATA, offset)
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert target.stat().st_mtime == MTIME
    [entry] = server.log
    assert entry["status"] == 206
    # Nothing before the end of the partial file is sent again; a full one
    # costs its last byte, which confirms the server version.
    assert entry["sent"] == SIZE - min(offset, SIZE - 1)
    assert dot_files(home) == []


CHANGES = {
    "newer": file(OTHER, MTIME + 60),
    "longer": file(OTHER + b"more", MTIME + 60),
    "shorter": file(OTHER[:-7], MTIME + 60),
}


@pytest.mark.parametrize("change", CHANGES)
@pytest.mark.parametrize("cut", [1, BLOCK, SIZE - 1])
@pytest.mark.parametrize("if_range", [True, False], ids=["apache", "no-if-range"])
def test_changed_server_file_never_yields_mixed_bytes(
    server, home, change, cut, if_range
):
    new = dict(CHANGES[change], if_range=if_range)
    server.serve(file(cut=cut), new)
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    _https.download(server.url, target)
    assert target.read_bytes() == new["data"]
    assert target.stat().st_mtime == new["mtime"]
    assert dot_files(home) == []


@pytest.mark.parametrize("cut", [1, BLOCK, SIZE - 1])
def test_cut_after_a_change_keeps_only_the_new_partial_file(server, home, cut):
    server.serve(file(cut=1), file(OTHER, MTIME + 60, cut=cut), file(OTHER, MTIME + 60))
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert dot_files(home) == [_files.partial_path(target, SIZE, MTIME + 60).name]
    _https.download(server.url, target)
    assert target.read_bytes() == OTHER


@pytest.mark.parametrize("offset", [1, BLOCK, SIZE - 1, SIZE])
def test_whole_file_to_a_ranged_request_replaces_the_partial_file(server, home, offset):
    server.serve(file(ranges=False))
    target = home / "file.bin"
    seed(target, OTHER, offset)  # wrong bytes under the right name
    _https.download(server.url, target)
    assert target.read_bytes() == DATA  # written from zero, never appended
    assert [entry["status"] for entry in server.log] == [200]


def test_whole_file_cut_after_a_ranged_request_restarts_the_partial_file(server, home):
    server.serve(file(ranges=False, cut=10), file())
    target = home / "file.bin"
    seed(target, OTHER, BLOCK)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    partial = _files.partial_path(target, SIZE, MTIME)
    assert partial.read_bytes() == DATA[:10]
    _https.download(server.url, target)
    assert target.read_bytes() == DATA


@pytest.mark.parametrize("offset", [1, BLOCK, SIZE])
def test_416_restarts_from_zero_within_one_attempt(server, home, offset):
    server.serve(file(status_416=True))
    target = home / "file.bin"
    seed(target, DATA, offset)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA
    assert [entry["status"] for entry in server.log] == [416, 200]
    assert server.ranges()[1] is None


def test_partial_file_longer_than_the_server_file_gets_416(server, home):
    # The same Last-Modified, but the server file was cut shorter in place.
    server.serve(file(DATA[:BLOCK]))
    target = home / "file.bin"
    seed(target, DATA, BLOCK + 5)
    _https.download(server.url, target, attempts=1)
    assert target.read_bytes() == DATA[:BLOCK]


def bad_ranges(offset):
    return [
        f"bytes {offset + 1}-{SIZE - 1}/{SIZE}",
        f"bytes {offset - 1}-{SIZE - 1}/{SIZE}",
        f"bytes {offset}-{SIZE - 1}/{SIZE + 1}",
        f"bytes {offset}-{SIZE}/{SIZE}",
        f"bytes {offset}-{offset - 1}/{SIZE}",
        f"bytes {offset}-{SIZE - 1}/*",
        f"items {offset}-{SIZE - 1}/{SIZE}",
        "",
    ]


@pytest.mark.parametrize("bad", bad_ranges(BLOCK))
def test_wrong_content_range_discards_the_partial_file(server, home, bad):
    server.serve(file(content_range=bad), file())
    target = home / "file.bin"
    partial = seed(target, DATA, BLOCK)
    with pytest.raises(TransferError, match="does not continue"):
        _https.download(server.url, target, attempts=1)
    assert not partial.exists()
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges()[1] is None


def test_206_of_another_version_discards_the_partial_file(server, home):
    # A server that honours Range without If-Range; Last-Modified tells.
    server.serve(file(OTHER, MTIME + 60, if_range=False))
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    _https.download(server.url, target)
    assert target.read_bytes() == OTHER
    assert [entry["status"] for entry in server.log] == [206, 200]


def test_encoded_206_discards_the_partial_file(server, home):
    server.serve(file(encoding="gzip"), file())
    target = home / "file.bin"
    seed(target, DATA, BLOCK)
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert [entry["status"] for entry in server.log] == [206, 200]


UNRESUMABLE = {
    "encoded": {"encoding": "gzip"},
    "fresh": {"date": MTIME},  # Date - Last-Modified < 1 s
    "no length": {"length": False},
    "no last modified": {"last_modified": False},
}


def interrupt_writes(monkeypatch):
    """Make the second write to a local file raise KeyboardInterrupt."""
    real = _files._LocalFile.write
    calls = []

    def write(self, data):
        calls.append(len(data))
        if len(calls) == 2:
            raise KeyboardInterrupt
        return real(self, data)

    monkeypatch.setattr(_files._LocalFile, "write", write)


@pytest.mark.parametrize("kind", UNRESUMABLE)
def test_answer_that_cannot_resume_keeps_no_partial_file(
    server, home, kind, monkeypatch
):
    options = UNRESUMABLE[kind]
    server.serve(file(**options))
    target = home / "file.bin"
    with monkeypatch.context() as patch:
        interrupt_writes(patch)
        with pytest.raises(KeyboardInterrupt):
            _https.download(server.url, target)
    assert dot_files(home) == []
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, None]
    if options.get("last_modified", True):
        assert target.stat().st_mtime == MTIME


def test_file_a_second_older_than_the_answer_resumes(server, home):
    server.serve(file(date=MTIME + 1, cut=BLOCK), file(date=MTIME + 1))
    target = home / "file.bin"
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert _files.partial_path(target, SIZE, MTIME).stat().st_size == BLOCK
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, f"bytes={BLOCK}-"]


@pytest.mark.parametrize(
    ("first", "second"),
    [(1, 2), (1, BLOCK), (BLOCK - 1, BLOCK + 1), (BLOCK, 2 * BLOCK), (2, SIZE - 1)],
)
def test_cut_resumed_answer_resumes_again(server, home, first, second):
    server.serve(file(cut=first), file(cut=second), file())
    target = home / "file.bin"
    partial = _files.partial_path(target, SIZE, MTIME)
    for cut in (first, second):
        with pytest.raises(TransferError):
            _https.download(server.url, target, attempts=1)
        assert partial.read_bytes() == DATA[:cut]
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, f"bytes={first}-", f"bytes={second}-"]


def test_local_write_failure_keeps_the_partial_file(server, home, monkeypatch):
    server.serve(file())
    target = home / "file.bin"
    real = _files._LocalFile.write
    calls = []

    def write(self, data):
        calls.append(len(data))
        if len(calls) == 2:
            raise PathError(f"cannot write {target}: disk full")
        return real(self, data)

    with monkeypatch.context() as patch:
        patch.setattr(_files._LocalFile, "write", write)
        with pytest.raises(PathError):
            _https.download(server.url, target)
    assert len(server.log) == 1  # a local failure is not retried
    partial = _files.partial_path(target, SIZE, MTIME)
    assert partial.read_bytes() == DATA[: partial.stat().st_size]
    _https.download(server.url, target)
    assert target.read_bytes() == DATA


def test_second_thread_downloading_the_same_file_is_refused(server, home):
    server.serve(file(stall=1.0))
    target = home / "file.bin"
    errors = []

    def download():
        try:
            _https.download(server.url, target)
        except TransferError as error:
            errors.append(error)

    first = threading.Thread(target=download)
    first.start()
    deadline = time.monotonic() + 5
    while not server.log and time.monotonic() < deadline:
        time.sleep(0.01)
    download()
    first.join()
    assert [type(error) for error in errors] == [_files.FileInUseError]
    assert target.read_bytes() == DATA
    assert len(server.log) == 1


def test_long_name_downloads_without_partial_file(server, home):
    server.serve(file(cut=BLOCK), file())
    target = home / ("n" * 240)
    with pytest.raises(TransferError):
        _https.download(server.url, target, attempts=1)
    assert dot_files(home) == []
    _https.download(server.url, target)
    assert target.read_bytes() == DATA


def test_stale_partial_file_is_removed_when_it_cannot_resume(server, home):
    server.serve(file(length=False))
    target = home / "file.bin"
    seed(target, DATA, BLOCK, mtime=MTIME - 60)
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert dot_files(home) == []


def test_interrupted_download_keeps_its_partial_file(server, home, monkeypatch):
    server.serve(file())
    target = home / "file.bin"
    real = _config.progress

    def interrupt(verb, name, total, done=0):
        report = real(verb, name, total, done)

        def callback(done, _total=None):
            report(done)
            if done >= BLOCK:
                raise KeyboardInterrupt

        return callback

    monkeypatch.setattr(_config, "progress", interrupt)
    with pytest.raises(KeyboardInterrupt):
        _https.download(server.url, target)
    monkeypatch.setattr(_config, "progress", real)
    partial = _files.partial_path(target, SIZE, MTIME)
    kept = partial.stat().st_size
    assert 0 < kept < SIZE
    assert not target.exists()
    _https.download(server.url, target)
    assert target.read_bytes() == DATA
    assert server.ranges() == [None, f"bytes={kept}-"]


def test_progress_counts_the_resumed_bytes(server, home, monkeypatch, caplog, capsys):
    caplog.set_level(logging.INFO, logger="plasmasds_utility")
    monkeypatch.setattr(_config, "_PROGRESS_SIZE", 1)
    server.serve(file())
    target = home / "file.bin"
    seed(target, DATA, BLOCK + 1)
    _https.download(server.url, target)
    assert f"resuming from {(BLOCK + 1) // 1_000_000} MB" in capsys.readouterr().err
    messages = [r.getMessage() for r in caplog.records]
    assert f"downloading {server.url}: 100 % (2 of 2 MB)" in messages


def test_download_locked_by_another_process_sends_no_request(
    server, home, other_process
):
    server.serve(file())
    target = home / "file.bin"
    if other_process(target) is None:
        pytest.skip("the lock was in use")
    with pytest.raises(_files.FileInUseError):
        _https.download(server.url, target)
    assert server.log == []
    assert not target.exists()
