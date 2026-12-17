"""Download private files and upload files over SFTP, with paramiko.

One SSH session per server (host, port and user) is opened on first use and reused
for the rest of the process.

Host keys: the user's ``~/.ssh/known_hosts`` is checked first, as plain ``ssh`` and
``sftp`` would; the keys shipped in the packaged defaults are used for a server that
file has no entry for. Unknown hosts are rejected, never added.

Login: the key set with ``set_ssh_key``, the keys in the SSH agent, and the standard
``~/.ssh/id_*`` files. The utility never asks for a passphrase: a saved key that has
one is used through the SSH agent.

Failures that retrying cannot fix (a host key mismatch, an unknown host, a rejected or
missing key, a key with a passphrase that is not in the agent) raise
:class:`AuthError` and are remembered until Python (or the Python kernel) restarts, so
later calls fail at once instead of trying again; the messages say so. A file found
missing on the server is remembered the same way, so asking again costs nothing.

A download that fails or is interrupted keeps what it received in a partial file
next to its target, named after the server file's size and modification time; the
next attempt or call continues it (see :func:`download`).

Uploads never replace a file on the server unless it is archived under another name
first, and readers on the server always see either the complete old file or the
complete new one. An upload is written to a staged file in the staging folder first;
a failed or interrupted one keeps it, and the next upload of the same local file
continues it (see :func:`upload`).

One SFTP transfer runs at a time per process; parallel calls take turns.
"""

import atexit
import errno
import os
import stat as stat_module
import threading
import time

import paramiko
from paramiko.hostkeys import HostKeyEntry, InvalidHostKey
from paramiko.sftp import CMD_EXTENDED, CMD_STATUS, SFTPError

from plasmasds_utility import _config, _files, _paths
from plasmasds_utility.exceptions import (
    AlreadyOnServerError,
    AuthError,
    ConfigError,
    PathError,
    PlasmasdsUtilityError,
    TransferError,
)

_BLOCK = 32768  # bytes per read, as paramiko's getfo


class NotOnServerError(TransferError):
    """The file is not on the private server (a TransferError that is not retried)."""


_lock = threading.Lock()
_sessions = {}  # (host, port, user) -> (SSHClient, SFTPClient)
_unavailable = {}  # (host, port, user) -> AuthError
_not_on_server = set()  # ((host, port, user), remote path) known to be missing
_KEEPALIVE = 60  # seconds between SSH keepalive messages on an idle session


def _server(settings):
    return settings["host"], settings["port"], settings["user"]


def _host_name(host, port):
    """Return the host as known_hosts names it."""
    return host if port == 22 else f"[{host}]:{port}"


def _load_key(path):
    """Load the configured private key.

    Loaded here rather than passed to paramiko as a file name: paramiko then tries
    every key type and reports the last loading error instead of a rejected login.

    Returns
    -------
    tuple
        ``(key, locked)``: the loaded key, or None if none is configured or the
        key has a passphrase (the SSH agent is then used for it), and whether it
        has a passphrase.

    Raises
    ------
    ConfigError
        If the file cannot be read as a private key.
    """
    if path is None:
        return None, False
    try:
        return paramiko.PKey.from_path(str(path)), False
    except (TypeError, paramiko.PasswordRequiredException) as error:
        if "encrypted" not in str(error) and not isinstance(
            error, paramiko.PasswordRequiredException
        ):
            raise ConfigError(
                f"cannot read {path} as an SSH private key: {error}"
            ) from error
        _config.logger.info(
            "the SSH key %s has a passphrase; using the SSH agent for it", path
        )
        return None, True
    except (
        ValueError,
        paramiko.SSHException,
        paramiko.UnknownKeyType,
        OSError,
    ) as error:
        # UnknownKeyType: a key type paramiko does not support, such as DSA.
        raise ConfigError(
            f"cannot read {path} as an SSH private key: {error}"
        ) from error


def _connect(settings, timeout, key):
    """Open an SSH session and an SFTP channel; raise paramiko or socket errors."""
    host, port, user = _server(settings)
    name = _host_name(host, port)
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    for line in settings["host_keys"]:
        try:
            entry = HostKeyEntry.from_line(f"{name} {line}")
        except InvalidHostKey:
            entry = None
        if entry is None or entry.key is None:
            raise ConfigError(f"invalid entry in host_keys: {line!r}")
        client.get_host_keys().add(name, entry.key.get_name(), entry.key)
    client.set_missing_host_key_policy(paramiko.RejectPolicy())
    try:
        client.connect(
            host,
            port=port,
            username=user,
            pkey=key,
            timeout=timeout,
            banner_timeout=timeout,
            auth_timeout=timeout,
            channel_timeout=timeout,
            allow_agent=True,
            look_for_keys=True,
        )
        # Keepalives stop a firewall from silently dropping an idle session.
        client.get_transport().set_keepalive(_KEEPALIVE)
        sftp = client.open_sftp()
        sftp.get_channel().settimeout(timeout)
    except BaseException:
        client.close()
        raise
    return client, sftp


_RESTART = (
    "then restart Python (or the Python kernel), because this failure is "
    "remembered until then"
)  # follows "and"; set_ssh_key() needs no restart, as it forgets failures


def _auth_error(error, settings, locked_key):
    """Return an AuthError for a failure that retrying cannot fix, else None.

    ``locked_key`` is the configured key file if it has a passphrase, else None.
    """
    host, port, user = _server(settings)
    name = _host_name(host, port)
    if isinstance(error, paramiko.BadHostKeyException):
        return AuthError(
            f"the host key of {name} does not match the trusted one (from "
            "~/.ssh/known_hosts, or else the key shipped with plasmasds_utility). "
            "If the server was reinstalled, remove its line from ~/.ssh/known_hosts "
            f"and {_RESTART}; otherwise do not connect: someone may be "
            "impersonating the server"
        )
    # paramiko signals "no key at all" and "unknown host" only with a plain
    # SSHException, so these two cases are told apart by its message text; the
    # tests would catch a change of wording in a new paramiko release.
    login_failed = isinstance(error, paramiko.AuthenticationException) or (
        isinstance(error, paramiko.SSHException)
        and "No authentication methods available" in str(error)
    )
    if login_failed and locked_key is not None:
        return AuthError(
            f"SSH login as {user}@{name} failed: the SSH key {locked_key} has a "
            "passphrase and the SSH agent could not log in with it; load it with "
            f"ssh-add, {_RESTART}"
        )
    if isinstance(error, paramiko.AuthenticationException):
        return AuthError(
            f"SSH login as {user}@{name} failed ({error}); set another key with "
            "plasmasds_utility.set_ssh_key(), which takes effect at once, or load "
            f"one into the SSH agent with ssh-add and {_RESTART}"
        )
    if login_failed:
        return AuthError(
            f"no SSH key found for {user}@{name}: set one with "
            "plasmasds_utility.set_ssh_key(), which takes effect at once, or load "
            f"one into the SSH agent with ssh-add and {_RESTART}"
        )
    if isinstance(error, paramiko.SSHException) and "not found in known_hosts" in str(
        error
    ):
        return AuthError(
            f"{name} is not a known host: it is neither in ~/.ssh/known_hosts nor "
            f"among the keys shipped with plasmasds_utility, so it is rejected; "
            f"if this is wrong, fix the host keys and {_RESTART}"
        )
    return None


def _alive(client):
    """Return whether an SSH session is still open."""
    transport = client.get_transport()
    return transport is not None and transport.is_active()


def _close(server):
    """Close and forget the session of one server, if any."""
    session = _sessions.pop(server, None)
    if session is not None:
        session[0].close()


def close_all():
    """Close every open session and forget remembered failures."""
    with _lock:
        for server in list(_sessions):
            _close(server)
        _unavailable.clear()
        _not_on_server.clear()


atexit.register(close_all)


def forget(settings):
    """Close the session of one server and forget its remembered login failure.

    The next request connects afresh; used by the connection check, which must
    test the connection as it is now.
    """
    server = _server(settings)
    with _lock:
        _close(server)
        _unavailable.pop(server, None)


def download(
    settings,
    remote,
    target,
    *,
    use_cache=True,
    if_missing=False,
    timeout=30,
    attempts=3,
    backoff=1.0,
):
    """Download a private file over SFTP to target, resuming an interrupted one.

    The data goes to a partial file next to target, named after the size and
    modification time of the server file (``.<name>.<size>-<mtime>.part``). A
    failed or interrupted download keeps it, and the next download of the same
    server file, in this attempt or a later call, continues it; a partial file
    of another version is removed. When complete, the file gets the server's
    modification time and is moved over target. A lock file next to target
    (``.<name>.lock``) keeps two processes from downloading it at once.

    Parameters
    ----------
    settings : dict
        The merged settings; ``host``, ``port``, ``user`` and ``host_keys`` are used.
    remote : pathlib.PurePosixPath
        The file on the server (see :func:`plasmasds_utility._paths.private_remote`).
    target : pathlib.Path
        Where to store it; missing directories are created, and an existing file is
        replaced only when the download is complete.
    use_cache : bool, default True
        False asks the server again for a file remembered as missing.
    if_missing : bool, default False
        True downloads nothing if target is a file when the transfer starts:
        another thread of this process downloaded it while this one waited.
    timeout : float, default 30
        Seconds to wait for the connection, the login and each read.
    attempts : int, default 3
        How many times to try. Connection errors, timeouts and truncated transfers
        are retried with a new session, from where the last attempt stopped; the
        failures below are not.
    backoff : float, default 1.0
        Seconds to wait before the second attempt; the wait doubles after each one.

    Returns
    -------
    pathlib.Path
        ``target``.

    Raises
    ------
    AuthError
        If the host key does not match, the host is unknown, or the login fails or
        no key is found. Remembered until Python restarts: later calls for the
        same server raise it again without connecting.
    TransferError
        If the file is not on the server (``NotOnServerError``; remembered until Python
        restarts), access to it is denied, the download still fails after the
        last attempt (the message names the partial file kept), or another
        process is downloading the same file (``FileInUseError``).
    ConfigError
        If the configured SSH key is missing, or a host key setting is invalid.
    PathError
        If the target directory cannot be created or the file cannot be written.
    ValueError
        If ``attempts`` is less than 1.
    """
    opened = []  # the partial files the attempts wrote to
    fetched = _run(
        settings,
        remote,
        lambda sftp: _fetch(sftp, remote, target, opened, if_missing),
        "download",
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        use_cache=use_cache,
        note=lambda: _kept_note(opened),
    )
    if fetched:
        _config.logger.info("downloaded %s to %s", remote, target)
    return target


def _kept_note(opened):
    """Return the note on the partial file a failed download keeps, if any.

    Only the partial file of the server version the last attempt to open the
    server file found is named, and only if it is still there.
    """
    if not opened or opened[-1] is None or not opened[-1].exists():
        return ""
    return (
        f"; the partial file {opened[-1]} is kept, and the next download of this "
        "file continues it"
    )


def _run(
    settings,
    remote,
    action,
    verb,
    *,
    timeout,
    attempts,
    backoff,
    use_cache,
    note=lambda: "",
):
    """Call action(sftp) on a session for settings, with bounded retries.

    Opens or reuses the session, raises remembered failures at once, remembers
    new AuthErrors and NotOnServerError, and retries other connection failures with a
    new session. With ``use_cache`` false, a file remembered as missing is asked
    for again. ``verb`` names the operation in messages; ``note()`` is added to
    the message of the error after the last attempt. Returns the result of
    action.
    """
    if attempts < 1:
        raise ValueError(f"attempts must be at least 1, got {attempts}")
    check_access(remote)
    server = _server(settings)
    for attempt in range(1, attempts + 1):
        with _lock:
            if server in _unavailable:
                # A fresh traceback each time, or the cached one grows per call.
                raise _unavailable[server].with_traceback(None)
            if use_cache and (server, str(remote)) in _not_on_server:
                raise NotOnServerError(f"{remote} is not on the private server")
            locked_key = None
            if server in _sessions and not _alive(_sessions[server][0]):
                _close(server)  # closed by the server: reconnect without a warning
            try:
                if server not in _sessions:
                    key_path = _config.ssh_key()
                    key, locked = _load_key(key_path)
                    locked_key = key_path if locked else None
                    _sessions[server] = _connect(settings, timeout, key)
                result = action(_sessions[server][1])
                _not_on_server.discard((server, str(remote)))
                return result
            except NotOnServerError:
                _not_on_server.add((server, str(remote)))
                raise
            except (paramiko.SSHException, OSError, EOFError) as error:
                auth_error = _auth_error(error, settings, locked_key)
                if auth_error is not None:
                    _close(server)
                    _unavailable[server] = auth_error
                    raise auth_error from error
                _close(server)
                last_error = error
            except PlasmasdsUtilityError:
                raise  # a refusal: the session is fine
            except BaseException:
                # Interrupted (Ctrl-C, say) in the middle of a request: the channel
                # may be out of step, so the next call starts a new session.
                _close(server)
                raise
        _config.logger.warning(
            "%s of %s failed (attempt %d of %d): %s",
            verb,
            remote,
            attempt,
            attempts,
            last_error,
        )
        if attempt < attempts:
            time.sleep(backoff * 2 ** (attempt - 1))
    raise TransferError(
        f"cannot {verb} {remote} on {server[0]} after {attempts} "
        f"attempt{'s' if attempts > 1 else ''}: {last_error}{note()}"
    ) from last_error


def check_access(remote):
    """Raise AuthError if ``PLASMASDS_SERVER_ACCESS`` keeps SFTP from being used.

    Parameters
    ----------
    remote : object
        What would be asked for, for the message.

    Raises
    ------
    AuthError
        If ``PLASMASDS_SERVER_ACCESS`` is not ``"all"``.
    """
    if _config.server_access() != "all":
        # Not remembered in _unavailable: the environment may change.
        raise AuthError(
            f"not contacting the server over SFTP for {remote}: "
            f"{_config.server_access_note()}"
        )


def listdir(settings, remote_dir, *, timeout=30, attempts=3, backoff=1.0):
    """Return the size and modification time of every file in a server directory.

    One request for the whole directory, so checking many files in one directory
    costs one round trip instead of one per file. The server is always asked,
    even if the directory was found missing before. Only regular files are
    returned: subdirectories and broken links are left out, and a symbolic link
    is described by its target (one extra request each), as :func:`stat` does.

    Parameters
    ----------
    settings : dict
        The merged settings, as for :func:`download`.
    remote_dir : pathlib.PurePosixPath
        The directory on the server.
    timeout, attempts, backoff
        As for :func:`download`.

    Returns
    -------
    dict
        Maps each entry name to ``(size, mtime)``.

    Raises
    ------
    AuthError, TransferError, ConfigError, ValueError
        As for :func:`download`; a missing directory raises ``NotOnServerError``.
    """

    def ask(sftp):
        try:
            entries = sftp.listdir_attr(str(remote_dir))
        except OSError as error:
            if _server_file_error(remote_dir, error) is None:
                raise
            raise _server_file_error(remote_dir, error) from error
        files = {}
        for entry in entries:
            name, attributes = entry.filename, entry
            if attributes.st_mode is not None and stat_module.S_ISLNK(
                attributes.st_mode
            ):
                # A listing describes the link itself; compare its target, as
                # get() does.
                try:
                    attributes = sftp.stat(f"{remote_dir}/{name}")
                except OSError:
                    continue  # a broken link is not a file
            mode = attributes.st_mode
            if mode is None or stat_module.S_ISREG(mode):
                files[name] = (attributes.st_size, attributes.st_mtime)
        return files

    return _run(
        settings,
        remote_dir,
        ask,
        "list",
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        use_cache=False,
    )


def exists(settings, remote, *, timeout=30, attempts=3, backoff=1.0):
    """Return whether a regular file is at remote on the private server.

    A symbolic link counts as its target. Missing, or anything else (a folder),
    is False; unlike :func:`stat`, a missing file is an answer, not an error, so
    it is not remembered as missing. The server is always asked.

    Parameters
    ----------
    settings, remote, timeout, attempts, backoff
        As for :func:`download`.

    Returns
    -------
    bool
        Whether a regular file is there.

    Raises
    ------
    AuthError, TransferError, ConfigError, ValueError
        As for :func:`download`; access denied is a TransferError, not False.
    """

    def ask(sftp):
        try:
            mode = sftp.stat(str(remote)).st_mode
        except FileNotFoundError:
            return False
        except OSError as error:
            if _server_file_error(remote, error) is None:
                raise
            raise _server_file_error(remote, error) from error
        return mode is None or stat_module.S_ISREG(mode)

    return _run(
        settings,
        remote,
        ask,
        "check",
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        use_cache=False,
    )


def stat(settings, remote, *, use_cache=True, timeout=30, attempts=3, backoff=1.0):
    """Return the size and modification time of a private file on the server.

    Parameters
    ----------
    settings, remote, use_cache, timeout, attempts, backoff
        As for :func:`download`.

    Returns
    -------
    tuple
        ``(size, mtime)``: the size in bytes and the POSIX modification time.

    Raises
    ------
    AuthError, TransferError, ConfigError, ValueError
        As for :func:`download`.
    """

    def ask(sftp):
        try:
            attributes = sftp.stat(str(remote))
        except OSError as error:
            if _server_file_error(remote, error) is None:
                raise
            raise _server_file_error(remote, error) from error
        return attributes.st_size, attributes.st_mtime

    return _run(
        settings,
        remote,
        ask,
        "check",
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        use_cache=use_cache,
    )


_MODE = 0o644  # uploaded files: readable by everyone, so the web server can serve them
_DIRECTORY_MODE = 0o755
_ERRORS = (paramiko.SSHException, OSError, EOFError)  # what a failed request raises
_TAIL = 1024 * 1024  # bytes of a staged file compared before it is continued
# Pipelined writes left unanswered at most: a failed one then lies in the tail.
_UNANSWERED = _TAIL // _BLOCK
_NAME_MAX = 255  # bytes in a file name on the server


def upload(
    settings,
    source,
    remote,
    *,
    archive_to=None,
    timeout=30,
    attempts=3,
    backoff=1.0,
):
    """Upload a local file to the server, never replacing a file unless archiving it.

    The file is written to a staged file in the staging folder first (see
    :func:`plasmasds_utility._paths.staged_path`): its path mirrors ``remote``
    below ``staging_root``, and its name holds the size and modification time of
    the local file, ``.<name>.<size>-<mtime_ns>.part``. Its size is confirmed and
    its mode set to 0644, and only then is it renamed to ``remote``. Missing
    folders, in the target tree and in the staging folder, are created with mode
    0755.

    An upload that fails or is interrupted keeps the staged file, and the next
    upload of the same local file, in this attempt or a later call, continues
    it. Before continuing, the last MiB of the staged file (or all of it, if
    smaller) is read back and compared with the local file; a staged file that
    differs, or is larger than the local file, is removed and the upload starts
    over. A staged file of another version of the local file is removed, and so
    is one the server reported a write error for (a full disk, say), because it
    may have a gap. The staged file is also removed when the local file changes
    during the upload, and when the server refuses the archive or the rename
    step; the next upload then starts over. Nothing else on the server is
    removed, except an archive name this upload made, when the replacement then
    fails.

    Without ``archive_to``, an existing ``remote`` is refused, also one that appears
    during the upload. With ``archive_to``, an existing ``remote`` is first given
    that second name (a hard link, so the file itself is not touched), and the new
    file then replaces ``remote`` in one atomic rename. If there was nothing to
    archive, the file is uploaded with a warning.

    Parameters
    ----------
    settings : dict
        The merged settings, as for :func:`download`; ``staging_root`` is used too.
    source : pathlib.Path
        The local file.
    remote : pathlib.PurePosixPath
        Where to put it on the server.
    archive_to : pathlib.PurePosixPath, optional
        Where to keep an existing ``remote``; must not exist.
    timeout, attempts, backoff
        As for :func:`download`. Only the upload to the staged file is retried,
        from where the last attempt stopped; archiving and renaming are tried
        once, because after a lost connection a retry could not tell whether
        they had happened.

    Returns
    -------
    int or None
        The modification time of the uploaded file on the server (the time its
        last data was written), or None if the server sent none. A replacement
        whose data was written no later than the modification time of the file
        it replaces, as a staged file finished in an earlier call can be, is given
        the later of this computer's current time and a time newer than that
        file's by the rule of ``get(update="if_newer")``, so users of the old file
        update to it.

    Raises
    ------
    TransferError
        If ``remote`` exists and ``archive_to`` is not given, ``archive_to``
        exists, access is denied, the server cannot make hard links, or the upload
        still fails after the last attempt. The message says which step failed
        and whether the file at ``remote`` is unchanged. A staged file the next
        upload continues is named as kept; after a failed rename the staged file
        and a new archive name are removed when that is safe, or else named. (A
        rename the server reports as failed but did, its answer lost, counts as
        done, with a warning.)
    AuthError, ConfigError, ValueError
        As for :func:`download`; ConfigError also for a ``staging_root`` that
        :func:`plasmasds_utility._paths.staging_folder` refuses.
    PathError
        If the local file cannot be read or changes during the upload, its staged
        file name would be longer than 255 bytes, or a configured root has a
        ``..`` part.
    """
    _paths.staging_folder(settings, remote.parent)  # checked before any request
    staged = None  # the staged file of the last attempt
    kept = False  # whether the staged file may be on the server

    def prepare(sftp):
        nonlocal staged, kept
        try:
            current = sftp.stat(str(remote))
            mode, existed = current.st_mode, True
        except FileNotFoundError:
            current, mode, existed = None, None, False
        if mode is not None and not stat_module.S_ISREG(mode):
            raise TransferError(
                f"cannot upload {remote}: it is a folder (or another non-file) on "
                "the server"
            )
        if existed and archive_to is None:
            raise AlreadyOnServerError(
                f"{remote} is already on the server; an upload replaces a file only "
                "when the old one is archived (archive_to)"
            )
        if archive_to is not None and _exists(sftp, archive_to):
            raise TransferError(
                f"cannot archive {remote} as {archive_to}: {archive_to} is already "
                "on the server"
            )
        try:  # before anything is made on the server
            file = open(source, "rb")  # noqa: SIM115 - closed below
        except OSError as error:
            raise PathError(f"cannot read {source}: {error}") from error
        with file:
            before = os.fstat(file.fileno())
            size = before.st_size
            staged = _paths.staged_path(settings, remote, size, before.st_mtime_ns)
            if len(staged.name.encode()) > _NAME_MAX:
                raise PathError(
                    f"cannot upload {source}: the name of its staged file, "
                    f"{staged.name}, is longer than {_NAME_MAX} bytes; use a "
                    "shorter name"
                )
            _make_dirs(sftp, remote.parent)
            if existed:  # before sending the data, so that a problem shows early
                _make_dirs(sftp, archive_to.parent)
            _make_dirs(sftp, staged.parent)
            _remove_stale(sftp, staged, remote.name)
            kept = True
            try:
                _send(sftp, _Source(file, source), staged, size, remote)
            except _ERRORS as error:
                if _is_status(sftp, error) and _remove(sftp, staged):
                    # Answered with an error status (a full disk, say): later
                    # pipelined writes may have succeeded around a gap.
                    _config.logger.info(
                        "removed the staged file %s after a write error", staged
                    )
                    kept = False
                raise
            after = os.fstat(file.fileno())
            if (size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                if _remove(sftp, staged):
                    kept = False
                raise PathError(
                    f"{source} changed during the upload; upload it again when "
                    "it is complete"
                )
        try:
            attributes = sftp.stat(str(staged))
            if attributes.st_size != size:
                raise ConnectionError(
                    f"upload cut short: {attributes.st_size} of {size} bytes are in "
                    f"the staged file {staged}"
                )
            sftp.chmod(str(staged), _MODE)
        except FileNotFoundError as error:
            # Its name is predictable: another upload's stale removal or a
            # cleanup may have removed it. The next attempt sends it again.
            raise ConnectionError(
                f"the staged file {staged} was removed during the upload"
            ) from error
        # The size, if it equals the size of the file being replaced.
        same_size = size if existed and current.st_size == size else None
        # The time the data was written: chmod and the rename do not change it.
        mtime = attributes.st_mtime
        if existed and None not in (mtime, current.st_mtime):
            newer = current.st_mtime + _config.NEWER_BY + 1
            if mtime < newer:
                # Not newer than the file it replaces by the rule of
                # get(update="if_newer") (resumed from an earlier call, say):
                # users with that file would not update to it.
                mtime = max(int(_now()), newer)
                sftp.utime(str(staged), (mtime, mtime))
        return existed, size, same_size, mtime

    reported = False  # whether a failure message already accounts for the files

    linking = False  # whether an archive name may have been made

    def finish(sftp):
        nonlocal reported, linking, kept
        reported = True
        step = "renaming it to"
        archived = False
        try:
            if existed:
                step = f"archiving the old {remote} as {archive_to} before replacing"
                linking = True
                _hardlink(sftp, remote, archive_to)
                archived = True
                step = "replacing"
                sftp.posix_rename(str(staged), str(remote))
            else:
                sftp.rename(str(staged), str(remote))
            kept = False
            linking = False
        except _ERRORS as error:
            # A rename either happened or did not; whether the staged file is
            # still there tells which, also when only the answer was lost. Its
            # name is predictable, so another upload or a cleanup may have
            # removed it: the file at remote must also be the staged file, by
            # its size and modification time.
            present = _exists_or_unknown(sftp, staged)
            renaming = archived or not existed
            moved = None  # whether remote is the staged file, None if unknown
            if renaming and present is False:
                moved = _is_version(sftp, remote, size, mtime)
            if moved:
                kept = False
                _config.logger.warning(
                    "the server reported a failure renaming %s to %s (%s), but the "
                    "file is in place",
                    staged,
                    remote,
                    error,
                )
            else:
                cause = error
                if not existed:
                    cause = f"{error}; did {remote} appear on the server meanwhile?"
                if renaming and present is True and type(error) is OSError:
                    # A generic failure, as OpenSSH reports a rename across file
                    # systems.
                    cause = (
                        f"{cause}; is staging_root on the same file system as {remote}?"
                    )
                if renaming and present is not True:
                    # The connection failed, or the staged file is gone without
                    # being at remote: an archive name may be the only copy.
                    stray = [staged] if present is None else []
                    if archived:
                        stray.append(archive_to)
                    gone = ", and the staged file is gone"
                    done = "replaced" if existed else "created"
                    outcome = f"it is not known whether {remote} was {done}"
                else:
                    # Nothing was renamed: remote is as it was, and the staged
                    # file and an archive name made here are spares.
                    stray = [] if _remove(sftp, staged) else [staged]
                    gone = ", and the staged file was removed"
                    if archived and not _remove(sftp, archive_to):
                        stray.append(archive_to)
                    outcome = (
                        "the server file is unchanged"
                        if existed
                        else f"{remote} was not created"
                    )
                    if (
                        existed
                        and not archived
                        and not isinstance(error, _NoHardLinksError)
                        and _exists_or_unknown(sftp, archive_to) is not False
                    ):
                        # The link may have been made with its answer lost, or
                        # someone else may have put a file there meanwhile.
                        outcome += (
                            f"; {archive_to} may now be on the server: if it has "
                            f"the same content as {remote}, this upload made it as a "
                            "second name of the old file, and it can be deleted "
                            "before trying again"
                        )
                raise TransferError(
                    f"uploaded {source} to the staged file {staged}, but "
                    f"{step} {remote} failed ({cause}); {outcome}"
                    + (
                        f"; left on the server: {', '.join(map(str, stray))}"
                        if stray
                        else gone
                    )
                ) from error

    try:
        existed, size, same_size, mtime = _run(
            settings,
            remote,
            _denied_is_final(prepare, remote),
            "upload",
            timeout=timeout,
            attempts=attempts,
            backoff=backoff,
            use_cache=False,
        )
        if same_size is not None:
            # Often new data (HDF5 files keep their size), but maybe the same file
            # again, which every user would then download again.
            _config.logger.warning(
                "replacing %s with a file of the same size (%d bytes); if it is "
                "the same file, the upload only makes every user download it again",
                remote,
                same_size,
            )
        if archive_to is not None and not existed:
            _config.logger.warning(
                "uploading %s to %s: there is nothing to archive as %s",
                source,
                remote,
                archive_to,
            )
        _run(
            settings,
            remote,
            finish,
            "upload",
            timeout=timeout,
            attempts=1,
            backoff=backoff,
            use_cache=False,
        )
    except TransferError as error:
        if kept and not reported:
            raise type(error)(f"{error}{_staged_note(staged)}") from error
        raise
    except BaseException:  # interrupted, for example with Ctrl-C
        if kept or linking:
            _config.logger.warning(
                "the upload of %s to %s was interrupted%s%s",
                source,
                remote,
                _staged_note(staged) if kept else "",
                f"; this may be left on the server: {archive_to}" if linking else "",
            )
        raise
    _config.logger.info(
        "uploaded %s to %s%s",
        source,
        remote,
        f", archiving the old file as {archive_to}" if existed else "",
    )
    return mtime


_STAGED_AGE = 3600  # seconds unchanged before a cleanup removes a staged file
_now = time.time  # bound here: the tests replace the time module to skip sleeps


def remove_staged(
    settings, folder, *, dry_run=False, timeout=30, attempts=3, backoff=1.0
):
    """Remove the staged files that interrupted uploads left in a staging folder.

    Looks below folder, with its subfolders, for regular files named as
    :func:`upload` names staged files, ``.<name>.<size>-<mtime_ns>.part``, and
    removes those not modified for at least an hour. SFTP has no locks, so a
    younger one may be an upload in progress, also of another user. Links are
    not followed, and nothing else is touched. A missing folder has none.

    Parameters
    ----------
    settings : dict
        The merged settings, as for :func:`download`.
    folder : pathlib.PurePosixPath
        A folder in the staging folder (see
        :func:`plasmasds_utility._paths.staging_folder`).
    dry_run : bool, default False
        True only lists the staged files, also younger ones, and removes nothing.
    timeout, attempts, backoff
        As for :func:`download`.

    Returns
    -------
    list of pathlib.PurePosixPath
        The files removed (with ``dry_run``, found), sorted.

    Raises
    ------
    AuthError, TransferError, ConfigError, ValueError
        As for :func:`download`; a folder that cannot be listed is a TransferError.
    """
    removed = []  # kept across attempts: a retry no longer finds these

    def clean(sftp):
        found = _staged_files(sftp, folder)
        if dry_run:
            return sorted(path for path, _ in found)
        oldest = _now() - _STAGED_AGE
        for path, mtime in found:
            if mtime is None or mtime > oldest:
                _config.logger.info("not removing %s: changed within the hour", path)
                continue
            try:
                sftp.remove(str(path))
            except FileNotFoundError:
                continue
            except OSError as error:
                if not _alive_sftp(sftp):
                    raise
                _config.logger.warning("cannot remove %s: %s", path, error)
                continue
            _config.logger.info("removed %s", path)
            removed.append(path)
        return sorted(removed)

    return _run(
        settings,
        folder,
        clean,
        "clean up",
        timeout=timeout,
        attempts=attempts,
        backoff=backoff,
        use_cache=False,
    )


def _staged_files(sftp, folder):
    """Return (path, mtime) of every staged file below folder on the server."""
    found = []
    pending = [folder]
    while pending:
        current = pending.pop()
        try:
            entries = sftp.listdir_attr(str(current))
        except FileNotFoundError:
            continue
        except PermissionError as error:
            raise TransferError(
                f"access to {current} is denied on the private server"
            ) from error
        for entry in entries:
            path = current / entry.filename
            mode = entry.st_mode
            if mode is not None and stat_module.S_ISDIR(mode):
                pending.append(path)  # a listing describes links as links
            elif (
                (mode is None or stat_module.S_ISREG(mode))
                and entry.filename.endswith(".part")
                and _files._leftover_of(entry.filename) is not None
            ):
                found.append((path, entry.st_mtime))
    return found


def _alive_sftp(sftp):
    """Return whether the SFTP channel and its connection are still open."""
    channel = sftp.get_channel()
    transport = channel.get_transport() if channel is not None else None
    return (
        channel is not None
        and not channel.closed
        and transport is not None
        and transport.is_active()
    )


def _staged_note(staged):
    """Return the note on a staged file an upload keeps on the server."""
    return (
        f"; the staged file {staged} may be kept on the server, and the next "
        "upload of the same local file continues it"
    )


def _send(sftp, source, staged, size, remote):
    """Write the local file to the staged file, continuing what is there.

    A staged file is continued from its end only if it is not larger than the
    local file and its last :data:`_TAIL` bytes equal the local bytes there;
    otherwise it is removed and written anew. It is opened with ``r+``, which
    writes at explicit offsets: in append mode OpenSSH ignores the offset, and
    after a lost connection writes still queued on the server could repeat
    data. Writes are pipelined, with at most :data:`_UNANSWERED` of them (one
    tail) waiting for their answers; the last one waits for all, so a write the
    server failed raises here. A failed write whose answer is never read, as the
    connection drops or the upload is interrupted, thus lies in the tail the
    next upload compares, and the gap it left is found.
    """
    offset = 0
    try:
        file = sftp.open(str(staged), "r+b")
    except FileNotFoundError:
        file = None
    if file is not None:
        try:
            offset = file.stat().st_size
            continues = offset is not None and _continues(
                sftp, source, staged, offset, size
            )
        except BaseException:
            file.close()
            raise
        if not continues:
            file.close()
            if _remove(sftp, staged):
                _config.logger.info(
                    "removed the staged file %s: it is not a start of %s",
                    staged,
                    source.path,
                )
            file = None
    if file is None:
        file, offset = sftp.open(str(staged), "wb"), 0
    callback = _config.progress("uploading", remote, size, done=offset)
    with file:
        file.seek(offset)
        source.seek(offset)
        file.set_pipelined(True)
        sent = offset
        while sent < size:
            data = source.read(min(_BLOCK, size - sent))
            if not data:
                break  # the local file shrank: the check after the upload says so
            if sent + len(data) >= size:
                # paramiko drops the answers to pipelined writes that it has not
                # read by the next request; unpipelined, this write reads them all.
                file.set_pipelined(False)
            # Before the write, so that also while waiting for an answer, no
            # more than a tail of writes is unanswered.
            _read_answers(file, _UNANSWERED - 1)
            file.write(data)
            sent += len(data)
            callback(sent, size)


def _read_answers(file, pending):
    """Read the answers to the oldest pipelined writes until pending are left.

    paramiko reads them only past 100 unanswered writes, more than a tail. A
    write the server failed raises here. Answers come in order, as OpenSSH
    sends them, so reading the oldest one drops no other.
    """
    requests = file._reqs  # paramiko keeps no public record of them
    while len(requests) > pending:
        kind, _ = file.sftp._read_response(requests.popleft())
        if kind != CMD_STATUS:
            raise SFTPError("Expected status")


def _continues(sftp, source, staged, offset, size):
    """Return whether the staged file of offset bytes is a start of the local file.

    Compares its last :data:`_TAIL` bytes (or all, if fewer) with the local file.
    """
    if offset > size:
        return False
    length = min(_TAIL, offset)
    if not length:
        return True
    with sftp.open(str(staged), "rb") as file:
        there = b"".join(file.readv([(offset - length, length)]))
    source.seek(offset - length)
    return there == source.read(length)


def _remove_stale(sftp, staged, name):
    """Remove the staged files of other versions of the local file for name."""
    try:
        entries = sftp.listdir_attr(str(staged.parent))
    except FileNotFoundError:
        return
    for entry in entries:
        if (
            entry.filename != staged.name
            and _files._leftover_of(entry.filename) == name
            and entry.filename.endswith(".part")
            and (entry.st_mode is None or stat_module.S_ISREG(entry.st_mode))
        ):
            path = staged.parent / entry.filename
            if _remove(sftp, path):
                _config.logger.info(
                    "removed the staged file %s of another version of the file",
                    path,
                )


def _is_status(sftp, error):
    """Return whether error is an error status the server answered with.

    A timeout or a lost connection is not: the staged file is then only
    incomplete, and the next attempt continues it.
    """
    if isinstance(error, (paramiko.SSHException, EOFError, TimeoutError)):
        return False
    if isinstance(error, ConnectionError):
        return False
    return _alive_sftp(sftp)


def _is_version(sftp, remote, size, mtime):
    """Return whether remote has this size and mtime on the server, None if unknown."""
    try:
        attributes = sftp.stat(str(remote))
    except FileNotFoundError:
        return False
    except _ERRORS:
        return None
    return (attributes.st_size, attributes.st_mtime) == (size, mtime)


def _denied_is_final(action, remote):
    """Wrap an upload action so that a missing or denied path is not retried."""

    def run(sftp):
        try:
            return action(sftp)
        except OSError as error:
            if error.errno not in (errno.ENOENT, errno.EACCES):
                raise
            raise TransferError(
                f"cannot upload {remote}: {error.strerror or error} on the server"
            ) from error

    return run


def _exists(sftp, remote):
    """Return whether anything is at remote on the server."""
    try:
        sftp.stat(str(remote))
    except FileNotFoundError:
        return False
    return True


def _exists_or_unknown(sftp, remote):
    """Return whether anything is at remote on the server, or None if unknown."""
    try:
        return _exists(sftp, remote)
    except _ERRORS:
        return None


def _make_dirs(sftp, directory):
    """Create directory and its missing parents on the server, with mode 0755.

    Raises TransferError if a file is in the way.
    """
    missing = []
    while directory != directory.parent:
        try:
            mode = sftp.stat(str(directory)).st_mode
        except FileNotFoundError:
            missing.append(directory)
            directory = directory.parent
            continue
        if mode is not None and not stat_module.S_ISDIR(mode):
            raise TransferError(
                f"cannot create a folder below {directory}: it is a file on the server"
            )
        break
    for path in reversed(missing):
        sftp.mkdir(str(path))
        sftp.chmod(str(path), _DIRECTORY_MODE)  # mkdir's mode is cut by the umask


class _Source:
    """The local file being uploaded; its read errors raise PathError.

    So a local problem is not mistaken for a transfer error and retried.
    """

    def __init__(self, file, path):
        self._file = file
        self.path = path

    def read(self, size=-1):
        try:
            return self._file.read(size)
        except OSError as error:
            raise PathError(f"cannot read {self.path}: {error}") from error

    def seek(self, offset):
        try:
            self._file.seek(offset)
        except OSError as error:
            raise PathError(f"cannot read {self.path}: {error}") from error


class _NoHardLinksError(OSError):
    """The server does not support OpenSSH's hard-link extension."""


def _hardlink(sftp, old, new):
    """Give the server file old the second name new (OpenSSH's extension).

    paramiko has no method for it, so the request is sent the way paramiko's own
    ``posix_rename`` sends ``posix-rename@openssh.com``.
    """
    try:
        sftp._request(CMD_EXTENDED, "hardlink@openssh.com", str(old), str(new))
    except OSError as error:
        if "unsupported" not in str(error).lower():
            raise
        raise _NoHardLinksError(
            "the server does not support hard links (hardlink@openssh.com), which "
            "archiving needs"
        ) from error


def _remove(sftp, path):
    """Remove a server file; return whether it is gone."""
    try:
        sftp.remove(str(path))
    except FileNotFoundError:
        return True
    except _ERRORS:
        return False
    return True


def _server_file_error(remote, error):
    """Return the error for a missing or forbidden server file, else None."""
    if isinstance(error, FileNotFoundError):
        return NotOnServerError(f"{remote} is not on the private server")
    if isinstance(error, PermissionError):
        return TransferError(f"access to {remote} is denied on the private server")
    return None


def _open_remote(sftp, remote):
    """Open a server file for reading; a missing or forbidden one is not retried."""
    try:
        return sftp.open(str(remote), "rb")
    except OSError as error:
        problem = _server_file_error(remote, error)
        if problem is None:
            raise
        raise problem from error


def _version(file, remote):
    """Return (size, mtime) of an open server file, from the file itself.

    Asked of the open file, not of its path, which a rename on the server could
    point at another file meanwhile. SFTP gives the mtime in whole seconds; it
    is None if the server gives none. A missing size raises TransferError.
    """
    attributes = file.stat()
    if attributes.st_size is None:
        raise TransferError(f"the server gives no size for {remote}")
    if attributes.st_mtime is None:
        return attributes.st_size, None
    return attributes.st_size, int(attributes.st_mtime)


def _fetch(sftp, remote, target, opened, if_missing=False):
    """Download one file over an open SFTP channel, resuming a partial file.

    The partial file (see :func:`_files.resuming`) is named after the server
    file's size and mtime, read from the open file. Data is read from the end
    of the partial file on, and the file is checked again at the end, so a file
    changed on the server during the transfer is not moved into place: the next
    attempt finds a new version and starts it afresh.

    A missing or forbidden server file raises TransferError and local file problems
    raise PathError; neither is retried. Other OSErrors are transfer failures, after
    which the partial file is kept for the next attempt, unless the server file
    changed during the transfer: then the partial file holds bytes of two
    versions and is removed. The partial file written to (None for a download
    that cannot resume, see :func:`_files.resuming`) is appended to opened.
    With if_missing, an existing target is left as it is. Returns whether the
    file was downloaded.
    """
    if if_missing and target.is_file():
        return False
    with _open_remote(sftp, remote) as file:
        size, mtime = _version(file, remote)
        _files.make_parent(target)  # only once the server has the file
        with _files.resuming(target, size, mtime) as partial:
            opened.append(partial.path)
            received = partial.offset
            callback = _config.progress("downloading", remote, size, done=received)
            if received < size:
                file.seek(received)
                # paramiko's default, unbounded prefetch: a bound makes it stop
                # prefetching for good once its requests are all answered, and the
                # rest of the file is then read block by block while the requests
                # still sent pile up unread (#33). Unbounded, a 1.1 GB download
                # needed 65 MB of memory.
                file.prefetch(size)
            while received < size:
                data = file.read(min(_BLOCK, size - received))
                if not data:
                    break
                partial.file.write(data)
                received += len(data)
                callback(received, size)
            if _version(file, remote) != (size, mtime):
                partial.discard()
                raise ConnectionError(
                    f"{remote} changed on the server during the transfer"
                )
            if received != size:
                raise ConnectionError(
                    f"transfer cut short: received {received} of {size} bytes"
                )
    return True
