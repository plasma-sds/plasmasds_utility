"""Download public files over HTTPS, streaming them to disk, resuming cut ones.

A download writes to a partial file next to the target, named after the
Content-Length and Last-Modified of the server's answer (see
:func:`plasmasds_utility._files.resuming_held`). A failed or interrupted download
keeps it, and the next one asks for the rest: ``Range: bytes=<its size>-`` with
``If-Range: <its Last-Modified>``. A date validator, not an ETag, so nothing but
the partial file's name is stored. The server answers 206 with the rest, which
must match the partial file in Content-Range and Last-Modified, or 200 with the
whole file of a new version, which replaces the partial file. Each attempt is
one request, under the lock of the target (see
:func:`plasmasds_utility._files.locked`). An answer that cannot resume (no
Content-Length, Last-Modified or Date, a Last-Modified before 1970 or less than a
second before the Date, or a Content-Encoding) is written through
:func:`plasmasds_utility._files.writing`, which removes its file on failure. The
target name never holds a partial file.
"""

import email.utils
import http.client
import re
import time
import urllib.error
import urllib.request

from plasmasds_utility import _config, _files
from plasmasds_utility._config import logger
from plasmasds_utility.exceptions import TransferError

_CHUNK = 1024 * 1024
_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


class NotOnServerError(TransferError):
    """The file is not on the public server (HTTP 404; not retried)."""


def _server_time(last_modified, url, *, download=True):
    """Return the Last-Modified header as a POSIX timestamp, or None.

    For a download, a missing or unusable header also logs a warning; a check
    (HEAD) reports it to its caller instead.
    """
    try:
        return email.utils.parsedate_to_datetime(last_modified).timestamp()
    except (TypeError, ValueError):
        if not download:
            return None
        logger.warning(
            "%s sent no usable Last-Modified header (%r); the local copy keeps the "
            "download time, so the update check cannot compare it with the server",
            url,
            last_modified,
        )
        return None


def _content_length(headers, url):
    """Return the Content-Length header as an int, or None if absent or malformed."""
    value = headers.get("Content-Length")
    if value is None:
        return None
    try:
        length = int(value)
        if length < 0:  # http.client reads such a body to the end, too
            raise ValueError(value)
        return length
    except ValueError:
        logger.warning(
            "%s sent a malformed Content-Length (%r); the size is not checked",
            url,
            value,
        )
        return None


def _resume_problem(headers, target, size, mtime):
    """Return why a 200 response cannot be written to a partial file, or None.

    The partial file is named after Content-Length and Last-Modified, and a
    later request sends that date in If-Range, so the date must be a strong
    validator: at least a second older than the Date of the response (RFC 9110,
    8.8.2.2). Ranges count encoded bytes, so an encoded response cannot resume.
    A date before 1970 does not fit the partial file name.
    """
    if size is None:
        return "no Content-Length"
    if mtime is None:
        return "no usable Last-Modified"
    if mtime < 0:  # partial file names hold whole seconds from 1970 on
        return "a Last-Modified before 1970"
    if headers.get("Content-Encoding"):
        return f"Content-Encoding {headers['Content-Encoding']}"
    try:
        date = email.utils.parsedate_to_datetime(headers.get("Date")).timestamp()
    except (TypeError, ValueError):
        return "no usable Date"
    if date - mtime < 1:
        return "changed less than a second before it was sent"
    if not _files.fits(target, size, mtime):
        return "the partial file name would be too long"
    return None


def _range_problem(headers, start, size, mtime):
    """Return why a 206 response does not continue the partial file, or None.

    Returns ``(problem, None)``, or ``(None, (first, last))`` with the range
    the response holds. It must hold bytes
    from start on of the server version in the partial file's name: the
    Content-Range starts at start and has size as its total, and Last-Modified
    is mtime.
    """
    if headers.get("Content-Encoding"):
        return f"Content-Encoding {headers['Content-Encoding']}", None
    match = _CONTENT_RANGE.fullmatch(headers.get("Content-Range") or "")
    if match is None:
        return f"Content-Range {headers.get('Content-Range')!r}", None
    first, last, total = (int(group) for group in match.groups())
    if first != start or last < first or total != size or last >= total:
        return (
            f"Content-Range {headers['Content-Range']!r}, asked for bytes "
            f"{start}- of {size}"
        ), None
    length = headers.get("Content-Length")
    if length is not None and length.strip() != str(last - first + 1):
        return f"Content-Length {length!r} for {last - first + 1} bytes", None
    modified = _server_time(headers.get("Last-Modified"), "", download=False)
    if modified is None or int(modified) != mtime:
        return f"Last-Modified {headers.get('Last-Modified')!r}", None
    return None, (first, last)


def _http_date(mtime):
    """Return mtime as an HTTP date, or None if it is out of range."""
    try:
        return email.utils.formatdate(mtime, usegmt=True)
    except (OverflowError, ValueError, OSError):
        return None


def _request(url, found, timeout):
    """Send the GET request of one attempt; return (response, start).

    With found (see :func:`_files.existing_partial`), asks for the bytes from
    start on, if the server file is still the version in the partial file's
    name (If-Range with its date). A full partial file asks for its last byte,
    which confirms the version.
    """
    if found is None:
        return urllib.request.urlopen(url, timeout=timeout), 0
    _, size, mtime, offset = found
    start = min(offset, size - 1)
    request = urllib.request.Request(
        url,
        headers={
            "Range": f"bytes={start}-",
            "If-Range": _http_date(mtime),
        },
    )
    return urllib.request.urlopen(request, timeout=timeout), start


def _fetch_once(url, target, timeout, opened):
    """Download url to target once, continuing a partial file if there is one.

    Holds the lock of target from before the request until the file is in
    place or the attempt fails. Raises HTTPError for an HTTP error status, and
    OSError or HTTPException for connection problems, timeouts, truncated
    transfers and answers that do not continue the partial file (which is
    then removed). The partial file to continue, and the one written to
    (None for a download that cannot resume), are appended to opened.
    """
    with _files.locked(target):
        found = _files.existing_partial(target)
        if found is not None and _http_date(found[2]) is None:
            logger.info("removing %s: its date cannot be sent", found[0])
            _files.remove_partials(target)
            found = None
        if found is not None:
            opened.append(found[0])  # kept if no answer comes
        try:
            response, start = _request(url, found, timeout)
        except urllib.error.HTTPError as error:
            if error.code != 416 or found is None:
                raise
            error.close()
            # The server has fewer bytes than the partial file: start afresh.
            logger.info("removing %s: the server has no bytes after it", found[0])
            _files.remove_partials(target)
            found = None
            response, start = _request(url, None, timeout)
        with response:
            if response.status == 206:
                _continue(url, target, response, found, start, opened)
            else:
                _write_whole(url, target, response, opened)


def _continue(url, target, response, found, start, opened):
    """Write the rest of the partial file found from a 206 response."""
    if found is None:
        raise ConnectionError(f"{url} sent part of the file (HTTP 206) unasked")
    path, size, mtime, offset = found
    problem, held = _range_problem(response.headers, start, size, mtime)
    if problem is not None:
        logger.info("removing %s: the server sent %s", path, problem)
        _files.remove_partials(target)
        raise ConnectionError(
            f"the answer does not continue {path} ({problem}); it is removed, "
            "and the next attempt starts from the beginning"
        )
    first, last = held
    with _files.resuming_held(target, size, mtime) as partial:
        opened.append(partial.path)
        if partial.offset != offset:
            raise ConnectionError(
                f"{partial.path} changed from {offset} to {partial.offset} bytes "
                "while its rest was asked for"
            )
        report = _config.progress("downloading", url, size, done=partial.offset)
        end = partial.offset  # the end of the partial file
        position = first  # where the next chunk starts in the server file
        while chunk := response.read(_CHUNK):
            if position + len(chunk) > last + 1:
                partial.discard()  # the bytes before may be wrong as well
                raise ConnectionError(f"{url} sent more than bytes {first}-{last}")
            if position + len(chunk) > end:
                partial.file.write(chunk[max(0, end - position) :])
                end = position + len(chunk)
            position += len(chunk)
            report(end)
        if end != size:
            raise ConnectionError(f"transfer cut short: have {end} of {size} bytes")


def _write_whole(url, target, response, opened):
    """Write the whole file from a 200 response, to a partial file if it can resume.

    The partial file is named after this response's Content-Length and
    Last-Modified. Partial files of target are removed first, also one of the
    same name: a 200 answer replaces it, and is never appended to it.
    """
    headers = response.headers
    expected = _content_length(headers, url)
    whole = None if expected is None else f"bytes 0-{expected - 1}/{expected}"
    if headers.get("Content-Range") not in (None, whole):
        # RFC 9110 gives Content-Range no meaning on a 200, but one naming only
        # part of the file means a broken proxy sent part of it as the whole.
        raise ConnectionError(
            f"{url} sent part of the file as a whole one (HTTP 200 with "
            f"Content-Range {headers['Content-Range']!r})"
        )
    mtime = _server_time(headers.get("Last-Modified"), url)
    problem = _resume_problem(headers, target, expected, mtime)
    _files.remove_partials(target)
    if problem is None:
        writer = _files.resuming_held(target, expected, int(mtime))
    else:
        logger.info("%s cannot resume if cut short: %s", url, problem)
        writer = _files.writing_afresh(target)
    with writer as partial:
        if problem is None:
            opened.append(partial.path)
            if partial.offset != 0:
                # Another writer, which the lock did not keep out (a network
                # file system), created it after it was removed.
                raise ConnectionError(
                    f"{partial.path} got {partial.offset} bytes from another writer "
                    "while the whole file was asked for"
                )
        else:
            opened.append(None)
            partial.mtime = mtime
        report = _config.progress("downloading", url, expected)
        done = 0
        while chunk := response.read(_CHUNK):
            partial.file.write(chunk)
            done += len(chunk)
            report(done)
        # A server that closes early gives a short read, not an exception.
        if expected is not None and done != expected:
            raise ConnectionError(
                f"transfer cut short: received {done} of {expected} bytes"
            )


def download(url, target, *, timeout=30, attempts=3, backoff=1.0):
    """Download a public file over HTTPS to target, resuming an interrupted one.

    The data goes to a partial file next to target, named after the size and
    modification time of the server file (``.<name>.<size>-<mtime>.part``). A
    failed or interrupted download keeps it, and the next download of the same
    server file, in this call or a later one, asks only for the rest; a partial
    file of another version is removed. A lock file next to target
    (``.<name>.lock``) keeps two processes from downloading it at once. An
    answer without Content-Length, a usable Last-Modified or a usable Date,
    with a Last-Modified before 1970 or a Content-Encoding, or of a file
    changed less than a second before it was sent, is downloaded from the
    beginning each time. An answer without
    Content-Length that ends by closing the connection cannot be told from one
    cut short, so such a cut goes unnoticed.

    The local file gets the server's modification time from the ``Last-Modified``
    header, which the update check relies on.

    Parameters
    ----------
    url : str
        The URL of the file.
    target : pathlib.Path
        Where to store it; missing directories are created, and an existing file is
        replaced only when the download is complete.
    timeout : float, default 30
        Seconds to wait for the connection and for each read.
    attempts : int, default 3
        How many times to try. Connection errors, timeouts, truncated transfers,
        server errors (HTTP 5xx) and answers that do not continue the partial
        file (which is then removed) are retried; other HTTP errors are not.
        A 416 to a request for the rest of a partial file removes it and asks
        for the whole file within the same attempt.
    backoff : float, default 1.0
        Seconds to wait before the second attempt; the wait doubles after each one.

    Returns
    -------
    pathlib.Path
        ``target``.

    Raises
    ------
    PathError
        If the target directory cannot be created or the file cannot be written.
    ValueError
        If ``attempts`` is less than 1.
    TransferError
        If the download fails (the message names the URL, the reason and the
        partial file kept), or another process is downloading the same file
        (``FileInUseError``).
    """
    if attempts < 1:  # before any I/O
        raise ValueError(f"attempts must be at least 1, got {attempts}")
    _files.make_parent(target)
    opened = []  # the partial files the attempts continued or wrote to
    _run(
        url,
        lambda: _fetch_once(url, target, timeout, opened),
        "download",
        attempts,
        backoff,
        note=lambda: _files.kept_note(opened),
    )
    logger.info("downloaded %s to %s", url, target)
    return target


def _run(url, action, verb, attempts, backoff, note=lambda: ""):
    """Call action() with bounded retries and backoff; return its result.

    HTTP 404 and other 4xx are not retried; 5xx, connection errors, timeouts and
    truncated transfers are. ``verb`` names the operation in messages;
    ``note()`` is added to the message of the error after the last attempt.
    """
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}")
    if _config.server_access() == "local":
        raise TransferError(
            f"not contacting the public server for {url}: "
            f"{_config.server_access_note()}"
        )
    if not url.startswith("https://"):
        logger.warning("using an unencrypted connection for %s", url)
    for attempt in range(1, attempts + 1):
        try:
            return action()
        except urllib.error.HTTPError as error:
            if error.code == 404:
                raise NotOnServerError(
                    f"{url} is not on the public server (HTTP 404)"
                ) from error
            if error.code < 500:
                raise TransferError(
                    f"cannot {verb} {url}: HTTP {error.code} {error.reason}"
                ) from error
            last_error = error
        except (OSError, http.client.HTTPException) as error:
            last_error = error
        logger.warning(
            "%s of %s failed (attempt %d of %d): %s",
            verb,
            url,
            attempt,
            attempts,
            last_error,
        )
        if attempt < attempts:
            time.sleep(backoff * 2 ** (attempt - 1))
    raise TransferError(
        f"cannot {verb} {url} after {attempts} attempt{'s' if attempts > 1 else ''}: "
        f"{last_error}{note()}"
    ) from last_error


def head(url, *, timeout=30, attempts=3, backoff=1.0):
    """Return the size and modification time of a public file, without its content.

    Sends an HTTP HEAD request and reads ``Content-Length`` and ``Last-Modified``;
    the update check compares them with the local copy.

    Parameters
    ----------
    url : str
        The URL of the file.
    timeout, attempts, backoff
        As for :func:`download`.

    Returns
    -------
    tuple
        ``(size, mtime)``: the size in bytes and the POSIX modification time, each
        None if the server does not send it.

    Raises
    ------
    TransferError
        If the file is not on the public server (HTTP 404), or the request still
        fails after the last attempt.
    ValueError
        If ``attempts`` is less than 1.
    """

    def ask():
        request = urllib.request.Request(url, method="HEAD")
        with urllib.request.urlopen(request, timeout=timeout) as response:
            headers = response.headers
        size = _content_length(headers, url)
        return size, _server_time(headers.get("Last-Modified"), url, download=False)

    return _run(url, ask, "check", attempts, backoff)
