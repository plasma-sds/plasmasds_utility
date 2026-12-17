"""Write files atomically: through a partial file moved into place when complete.

:func:`writing` is used for the user configuration file and for downloads that
cannot resume: a failed or interrupted write removes its partial file.
:func:`resuming` is used for SFTP downloads, and :func:`resuming_held` for HTTPS
downloads, which take the lock themselves: a failed or interrupted download keeps
its partial file, and the next download of the same server file continues it. In
all of them, the target name only ever holds a complete file.

:func:`locked` keeps two processes from writing the same target at once, with a
lock file next to it.
"""

import contextlib
import errno
import logging
import os
import secrets
import stat
import threading
from pathlib import Path

from plasmasds_utility.exceptions import PathError, TransferError

if os.name == "nt":
    import msvcrt
else:
    import fcntl

logger = logging.getLogger("plasmasds_utility")


class FileInUseError(TransferError):
    """Another process is writing the same local file (a TransferError, not retried)."""


_held_guard = threading.Lock()
_held = set()  # the lock files this process holds, as normalised absolute paths
_LOCK_TRIES = 10  # a POSIX lock file removed or replaced while being locked
# Errors that mean "locked by someone else", and "this file system cannot lock".
# msvcrt.locking: EACCES, EBUSY, a Windows lock violation (33) and EDEADLOCK.
_CONTENDED = (
    {13, 16, 33, 36}
    if os.name == "nt"
    else {errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES}
)
_UNSUPPORTED = {errno.ENOSYS, errno.ENOLCK, errno.EOPNOTSUPP}
_NAME_MAX = 255  # bytes in a file name, on most file systems


def lock_path(target):
    """Return the lock file of target: ``.<name>.lock`` next to it."""
    return target.parent / f".{target.name}.lock"


def _in_use(target):
    return FileInUseError(
        f"another process is downloading {target}; try again when it has finished"
    )


def _try_lock(fd):
    """Take a non-blocking exclusive lock on fd; raise OSError if that fails."""
    if os.name == "nt":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _acquire(path, target):
    """Open and lock the lock file path; return its fd, or None if it cannot lock.

    On POSIX the locked file must still be the one at path: a holder removes
    it when done (see :func:`_release`), and a process that opened it just
    before then would otherwise hold a lock on a file nobody else sees.
    """
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    for _ in range(_LOCK_TRIES):
        read_only = False
        try:
            fd = os.open(path, flags, 0o666)
        except PermissionError as error:
            read_only = True
            # Left by another user in a shared folder, say: a lock needs no
            # write access to its file.
            try:
                fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0))
            except OSError:
                raise PathError(
                    f"cannot create the lock file {path}: {error}"
                ) from error
        except OSError as error:
            raise PathError(f"cannot create the lock file {path}: {error}") from error
        try:
            _try_lock(fd)
        except OSError as error:
            os.close(fd)
            if error.errno in _CONTENDED:
                raise _in_use(target) from error
            # NFS refuses an exclusive lock on a file opened read-only (EBADF).
            if error.errno in _UNSUPPORTED or (
                read_only and error.errno == errno.EBADF
            ):
                logger.warning(
                    "cannot lock %s (%s), so two processes downloading this "
                    "file at once are not kept apart",
                    path,
                    error,
                )
                return None
            raise PathError(f"cannot lock {path}: {error}") from error
        if os.name == "nt":
            return fd
        try:
            on_disk = os.stat(path)
        except FileNotFoundError:
            on_disk = None
        mine = os.fstat(fd)
        if on_disk is not None and (on_disk.st_dev, on_disk.st_ino) == (
            mine.st_dev,
            mine.st_ino,
        ):
            return fd
        os.close(fd)
    raise PathError(f"cannot lock {path}: it was replaced {_LOCK_TRIES} times")


def _release(fd, path):
    """Remove the lock file path and release the lock on fd.

    On POSIX the file is removed while still locked, so nobody can lock it
    after it is released and still believe it is the lock file. On Windows a
    file open elsewhere cannot be removed, so it is unlocked and closed first,
    and removed only if nobody else has it open. A file with content is left
    alone: :func:`locked` writes nothing, so it is someone else's file.
    """
    if fd is None:  # not locked: the file system cannot
        _unlink_empty(path)
        return
    if os.name == "nt":
        try:
            # Closing the file releases the lock as well, so a failed unlock
            # must not fail the download that is already done.
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        finally:
            os.close(fd)
        _unlink_empty(path)
        return
    try:
        if os.fstat(fd).st_size == 0:  # the file at path, checked when locked
            with contextlib.suppress(OSError):  # gone, or not this user's to remove
                os.unlink(path)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _unlink_empty(path):
    """Remove path if it is an empty file; a file with content is not a lock file."""
    with contextlib.suppress(OSError):
        if os.stat(path).st_size == 0:
            os.unlink(path)


@contextlib.contextmanager
def locked(target):
    """Hold the lock of target, so no other process writes it meanwhile.

    The lock is taken on the file ``.<name>.lock`` next to target (see
    :func:`lock_path`), without waiting, and released when the block ends or the
    process does; the lock file is removed on release if it is empty and this
    user may remove it. A second request for the
    same target in this process (by another thread, say) is refused as well,
    without touching the lock file.

    The lock is a safeguard, not a guarantee: on network file systems (NFS,
    Lustre, GPFS) a lock may silently not keep other machines out, and a file
    system without locks gives a warning and no lock. :func:`resuming` stays
    consistent without it.

    Parameters
    ----------
    target : pathlib.Path
        The file to lock. Its directory must exist.

    Raises
    ------
    FileInUseError
        If another process or thread holds the lock.
    PathError
        If the lock file cannot be created or locked.
    """
    path = lock_path(target)
    key = os.path.normcase(os.path.abspath(path))
    with _held_guard:
        if key in _held:
            raise _in_use(target)
        _held.add(key)
    try:
        fd = _acquire(path, target)
        try:
            yield
        finally:
            _release(fd, path)
    finally:
        with _held_guard:
            _held.discard(key)


class _Partial:
    """The file being written; set ``mtime`` to give the result that timestamp."""

    def __init__(self, file):
        self.file = file
        self.mtime = None


def make_parent(target):
    """Create the directory of target if needed.

    Parameters
    ----------
    target : pathlib.Path
        The file whose directory is created.

    Raises
    ------
    PathError
        If the directory cannot be created, for example because a file has its name.
    """
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise PathError(
            f"cannot create the directory {target.parent}: {error}"
        ) from error


def _local_error(target, error):
    return PathError(f"cannot write {target}: {error}")


class _LocalFile:
    """The open temporary file, whose write errors become PathError.

    So a full disk is not mistaken for a transfer error and retried.
    """

    def __init__(self, file, target):
        self._file = file
        self._target = target

    def write(self, data):
        view = memoryview(data)
        try:
            while view:  # an unbuffered file may write less than it is given
                view = view[self._file.write(view) :]
        except OSError as error:
            raise _local_error(self._target, error) from error
        return len(data)

    def tell(self):
        return self._file.tell()


@contextlib.contextmanager
def _opened(fd, target, buffering=-1):
    """Yield fd as a binary file for writing, and close it after the block.

    An error closing it after a successful block (the last buffered data not
    fitting on the disk, say) becomes :class:`PathError`. After a failed block
    the block's own error is raised.
    """
    file = os.fdopen(fd, "wb", buffering=buffering)
    try:
        yield file
    except BaseException:
        with contextlib.suppress(OSError):
            file.close()
        raise
    try:
        file.close()
    except OSError as error:
        raise _local_error(target, error) from error


def _create(target):
    """Create a new, empty temporary file next to target; return (fd, path).

    Created with mode ``0o666`` like any new file, so the umask and a default
    ACL of the folder apply as usual (``tempfile`` would force ``0o600``, which
    a shared group folder cannot read, #25). A name already taken is retried.
    """
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
    for _ in range(100):
        path = target.parent / f".{target.name}.{secrets.token_hex(4)}.part"
        try:
            return os.open(path, flags, 0o666), path
        except FileExistsError:
            continue
    raise FileExistsError(f"no free temporary name next to {target}")


@contextlib.contextmanager
def writing(target):
    """Write target atomically.

    Yields an object whose ``file`` is a binary file opened in the target's
    directory, under a unique ``.part`` name, with the permissions any new file
    of the user gets there (see :func:`_create`). When the block ends normally the file
    is closed, given the timestamp in ``mtime`` if one was set, and moved over
    target with :func:`os.replace`. If the block raises, the temporary file is
    removed and an existing target is left unchanged.

    A failure to set the timestamp only logs a warning: the content matters more.
    Every other local failure (creating, writing, flushing or moving the file)
    raises :class:`PathError`, which download retries do not catch: a full disk or
    an unwritable directory is not a transfer error.

    Parameters
    ----------
    target : pathlib.Path
        The file to write. Its directory must exist (see :func:`make_parent`).

    Yields
    ------
    object
        With attributes ``file`` (with ``write`` and ``tell``) and ``mtime``
        (None, or a POSIX timestamp to set).

    Raises
    ------
    PathError
        If the file cannot be created, written or moved into place.
    """
    try:
        fd, temporary = _create(target)
    except OSError as error:
        raise _local_error(target, error) from error
    try:
        with _opened(fd, target) as file:
            partial = _Partial(_LocalFile(file, target))
            yield partial
            try:
                file.flush()
            except OSError as error:
                raise _local_error(target, error) from error
        if partial.mtime is not None:
            try:
                os.utime(temporary, (partial.mtime, partial.mtime))
            except OSError as error:
                logger.warning(
                    "cannot set the modification time of %s: %s", target, error
                )
        try:
            os.replace(temporary, target)
        except OSError as error:
            raise _local_error(target, error) from error
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise


def partial_path(target, size, mtime):
    """Return the partial file of target for one server version.

    ``.<name>.<size>-<mtime>.part`` next to target, from the size and the
    modification time (whole seconds) of the server file, so a later download
    of the same server file finds it, and one of a changed file does not.
    """
    return target.parent / f".{target.name}.{size}-{int(mtime)}.part"


def _is_version(text):
    """Return whether text is the middle of a partial file name of a target."""
    size, dash, mtime = text.partition("-")
    if dash:  # <size>-<mtime>
        return size.isascii() and size.isdigit() and mtime.isascii() and mtime.isdigit()
    # <8 hex digits>: a temporary file of writing(), as downloads used before.
    return len(text) == 8 and all(c in "0123456789abcdef" for c in text)


def partial_files(target):
    """Return the partial files of target that exist, for any server version.

    Read from the right, so the partial files of another target whose name
    starts with this one's (``x.h5`` next to ``x``) are not included.

    Parameters
    ----------
    target : pathlib.Path
        The file the partial files are for.

    Returns
    -------
    list of pathlib.Path
        Sorted; empty if the directory does not exist.
    """
    prefix = f".{target.name}."
    try:
        names = os.listdir(target.parent)
    except FileNotFoundError:
        return []
    return sorted(
        target.parent / name
        for name in names
        if name.startswith(prefix)
        and name.endswith(".part")
        and _is_version(name[len(prefix) : -len(".part")])
    )


def existing_partial(target):
    """Return the partial file of target to continue, with its server version.

    Of the partial files ``.<name>.<size>-<mtime>.part`` of target (see
    :func:`partial_path`), the one written last is chosen. An empty one, or one
    larger than the size in its name, holds nothing to continue and is removed.
    The random-named files of :func:`writing` are not continued. The caller
    holds the lock of target (see :func:`locked`).

    Parameters
    ----------
    target : pathlib.Path
        The file the partial file is for.

    Returns
    -------
    tuple or None
        ``(path, size, mtime, offset)``: the partial file, the size and
        modification time of the server file in its name, and its own size;
        None if there is none to continue.

    Raises
    ------
    PathError
        If the folder cannot be read or a useless partial file cannot be removed.
    """
    prefix = f".{target.name}."
    found = []
    try:
        for path in partial_files(target):
            size, dash, mtime = path.name[len(prefix) : -len(".part")].partition("-")
            if not dash:
                continue  # a temporary file of writing()
            try:
                status = os.stat(path)
            except FileNotFoundError:
                continue
            if 0 < status.st_size <= int(size):
                found.append(
                    (status.st_mtime, path, int(size), int(mtime), status.st_size)
                )
                continue
            logger.info("removing %s: it holds nothing to continue", path)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(path)
    except OSError as error:
        raise _local_error(target, error) from error
    if not found:
        return None
    return max(found)[1:]


def kept_note(opened):
    """Return the note on the partial file a failed download keeps, if any.

    opened lists the partial files the attempts continued or wrote to (None
    for an attempt that cannot resume). Only the last one is named, and only if it is still
    there.
    """
    if not opened or opened[-1] is None or not opened[-1].exists():
        return ""
    return (
        f"; the partial file {opened[-1]} is kept, and the next download of this "
        "file continues it"
    )


class _Resume:
    """The partial file being written, and where writing starts.

    Call ``discard()`` before raising to remove the partial file, when its
    content is known to be wrong.
    """

    def __init__(self, file, offset, path):
        self.file = file
        self.offset = offset
        self.path = path
        self.discarded = False

    def discard(self):
        self.discarded = True


def _open_at(path):
    """Open path for writing without truncating it, creating it if needed.

    Created with mode ``0o666``, as in :func:`_create` (#25). Not in append
    mode: data is written at the offset the caller seeks to.
    """
    flags = os.O_WRONLY | os.O_CREAT | getattr(os, "O_BINARY", 0)
    return os.open(path, flags, 0o666)


def _open_partial(path, size):
    """Open the partial file path of a size-byte file; return (fd, offset).

    The offset is the size of the file opened, measured on the open file. A
    size measured on the path could be that of a file another writer moved
    into place meanwhile, and writing at it into a new, empty file would leave
    zeros before the data. A file larger than size is removed, and so is one
    this user may not write (left by another user in a shared folder, say).
    """
    for _ in range(_LOCK_TRIES):
        try:
            fd = _open_at(path)
        except PermissionError:
            if not os.path.isfile(path):
                raise  # the folder cannot be written
            logger.info("removing %s: it cannot be written", path)
            os.unlink(path)
            continue
        offset = os.fstat(fd).st_size
        if offset <= size:
            return fd, offset
        os.close(fd)
        with contextlib.suppress(FileNotFoundError):
            os.unlink(path)
    raise OSError(f"{path} keeps growing past {size} bytes")


def _is_complete(target, size, mtime):
    """Return whether target has this size and modification time."""
    try:
        status = os.stat(target)
    except FileNotFoundError:
        return False
    return status.st_size == size and int(status.st_mtime) == int(mtime)


def _finish(partial, identity, target, size, mtime):
    """Give the complete partial file the server's mtime and move it over target.

    If the partial file is gone, another process (whose lock did not keep this
    one out) finished it. Then target must be complete: either the very file
    this process wrote to (``identity``, its device and inode), whose mtime
    the last writes changed again, or a file of this size and mtime.
    """
    try:
        actual = os.stat(partial).st_size
        if actual != size:
            raise PathError(
                f"cannot write {target}: {partial} has {actual} bytes, expected {size}"
            )
        try:
            os.utime(partial, (mtime, mtime))
        except FileNotFoundError:
            raise
        except OSError as error:
            logger.warning("cannot set the modification time of %s: %s", target, error)
        os.replace(partial, target)
    except FileNotFoundError as error:
        with contextlib.suppress(OSError):
            status = os.stat(target)
            if (status.st_dev, status.st_ino) == identity and status.st_size == size:
                os.utime(target, (mtime, mtime))
                return
        if not _is_complete(target, size, mtime):
            raise PathError(
                f"cannot write {target}: {partial} was removed by someone else"
            ) from error
    except OSError as error:
        raise _local_error(target, error) from error


@contextlib.contextmanager
def resuming(target, size, mtime):
    """Write target through a partial file that a failed attempt keeps.

    Holds the lock of target (see :func:`locked`) for the whole block, and
    otherwise works as :func:`resuming_held`.

    Parameters
    ----------
    target, size, mtime
        As for :func:`resuming_held`.

    Yields
    ------
    object
        As :func:`resuming_held` does.

    Raises
    ------
    FileInUseError
        If another process or thread is writing target.
    PathError
        If the partial file cannot be created, written or moved into place.
    """
    with locked(target), resuming_held(target, size, mtime) as partial:
        yield partial


def remove_partials(target, keep=None):
    """Remove the partial files of target, except keep.

    With keep, the others are of another server version, which is logged.

    Raises
    ------
    PathError
        If the folder cannot be read or a partial file cannot be removed.
    """
    try:
        for path in partial_files(target):
            if path != keep:
                if keep is not None:
                    logger.info("removing %s: the server file has changed", path)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(path)
    except OSError as error:
        raise _local_error(target, error) from error


@contextlib.contextmanager
def writing_afresh(target):
    """Remove the partial files of target, then write it with :func:`writing`.

    For a download that cannot resume: partial files of target from earlier
    downloads are stale, also the random-named ones a killed :func:`writing`
    leaves. The caller holds the lock of target (see :func:`locked`).

    Parameters
    ----------
    target : pathlib.Path
        The file to write. Its directory must exist (see :func:`make_parent`).

    Yields
    ------
    object
        As :func:`writing` does.

    Raises
    ------
    PathError
        If a partial file cannot be removed, or as for :func:`writing`.
    """
    remove_partials(target)
    with writing(target) as written:
        yield written


def fits(target, size, mtime):
    """Return whether the partial file name of target fits in a file name."""
    return len(os.fsencode(partial_path(target, size, mtime).name)) <= _NAME_MAX


@contextlib.contextmanager
def resuming_held(target, size, mtime):
    """Write target through a partial file that a failed attempt keeps.

    The caller holds the lock of target (see :func:`locked`) for the whole
    block. The partial file is named after the server version (see
    :func:`partial_path`); partial files of target for other versions are
    removed, and so is one larger than ``size`` or one this user may not
    write. The block gets the partial file opened at its current end, measured
    on the open file, which is where writing continues. Writes go to the disk
    unbuffered.

    When the block ends normally, the partial file must have ``size`` bytes: it
    gets ``mtime`` and is moved over target with :func:`os.replace`. If the block
    raises, the partial file is kept for the next attempt, unless it is empty
    or the block called ``discard()``, and target is left unchanged.

    The partial file is written only at explicit offsets and never truncated,
    so two writers of the same server version write the same bytes in the same
    places even when the lock does not keep them apart (see :func:`locked`).

    A failure to set the timestamp only logs a warning. Every other local
    failure raises :class:`PathError`, which download retries do not catch.

    Parameters
    ----------
    target : pathlib.Path
        The file to write. Its directory must exist (see :func:`make_parent`).
    size : int
        The size of the server file, in bytes.
    mtime : int or None
        The modification time of the server file, in whole seconds. None
        (unknown), or a partial file name longer than a file system allows
        (see :func:`fits`), writes target through :func:`writing_afresh`
        from the start: then ``offset`` is 0 and ``path`` None.

    Yields
    ------
    object
        With attributes ``file`` (with ``write`` and ``tell``), positioned at
        ``offset``; ``offset``, the number of bytes already there; ``path``, the
        partial file; and ``discard()``, to remove the partial file when the
        block raises (its content is wrong).

    Raises
    ------
    PathError
        If the partial file cannot be created, written or moved into place.
    """
    if mtime is None or not fits(target, size, mtime):
        with writing_afresh(target) as written:
            written.mtime = mtime
            yield _Resume(written.file, 0, None)
        return
    partial = partial_path(target, size, mtime)
    remove_partials(target, keep=partial)
    try:
        fd, offset = _open_partial(partial, size)
        opened = os.fstat(fd)
    except OSError as error:
        raise _local_error(target, error) from error
    resume = None
    try:
        # Unbuffered: what arrived is on disk at once, also for a process
        # killed without warning, and a full disk shows at that write.
        with _opened(fd, target, buffering=0) as file:
            try:
                file.seek(offset)
            except OSError as error:
                raise _local_error(target, error) from error
            resume = _Resume(_LocalFile(file, target), offset, partial)
            yield resume
            try:
                file.flush()
            except OSError as error:
                raise _local_error(target, error) from error
    except BaseException:
        with contextlib.suppress(OSError):
            discarded = resume is not None and resume.discarded
            if discarded or os.stat(partial).st_size == 0:
                os.unlink(partial)
        raise
    _finish(partial, (opened.st_dev, opened.st_ino), target, size, mtime)


def _leftover_of(name):
    """Return the target name a partial or lock file name belongs to, or None.

    Only names :func:`resuming` and :func:`locked` give count:
    ``.<name>.<size>-<mtime>.part`` and ``.<name>.lock``.
    """
    if not name.startswith("."):
        return None
    if name.endswith(".lock"):
        return name[1 : -len(".lock")] or None
    if name.endswith(".part"):
        base, dot, version = name[1 : -len(".part")].rpartition(".")
        if dot and base and "-" in version and _is_version(version):
            return base
    return None


def _contains(outer, inner):
    """Return whether the real path outer is inner or one of its parents."""
    try:
        return os.path.commonpath([outer, inner]) == outer
    except ValueError:  # on different drives (Windows)
        return False


def remove_leftovers(directory, *, dry_run=False):
    """Remove the partial and lock files that interrupted downloads left behind.

    Looks below directory for ``.<name>.<size>-<mtime>.part`` files (see
    :func:`partial_path`) and empty ``.<name>.lock`` files (see
    :func:`lock_path`). Links to folders are followed, as downloads go into
    them, but each real folder is searched once, and a link to a folder that
    contains directory (the home folder, say) is skipped. For each target,
    takes its lock without waiting: a target locked by a running download is
    skipped, and otherwise its partial files are removed, and then its lock
    file, while the lock is held. Nothing else
    is touched.

    Parameters
    ----------
    directory : pathlib.Path
        The folder to search, with its subfolders.
    dry_run : bool, default False
        True only lists the files found, including those of running downloads,
        and removes nothing.

    Returns
    -------
    list of pathlib.Path
        The files removed (with ``dry_run``, found), sorted.
    """
    found = {}  # target -> its partial and lock files
    top = os.path.realpath(directory)
    seen = set()
    for folder, folders, names in os.walk(directory, followlinks=True):
        real = os.path.realpath(folder)
        if real in seen or (real != top and _contains(real, top)):
            folders[:] = []  # walked already, or a link to a parent folder
            continue
        seen.add(real)
        for name in names:
            target_name = _leftover_of(name)
            if target_name is None:
                continue
            path = Path(folder, name)
            try:
                status = os.lstat(path)
            except OSError:
                continue
            if not stat.S_ISREG(status.st_mode):
                continue
            if name.endswith(".lock") and status.st_size:
                continue  # not a lock file of locked(), which writes nothing
            found.setdefault(Path(folder, target_name), []).append(path)
    if dry_run:
        return sorted(path for paths in found.values() for path in paths)
    removed = []
    for target, paths in sorted(found.items()):
        try:
            with locked(target):
                for path in paths:
                    if path.suffix != ".part":
                        continue
                    try:
                        os.unlink(path)
                    except FileNotFoundError:
                        continue
                    except OSError as error:
                        logger.warning("cannot remove %s: %s", path, error)
                        continue
                    removed.append(path)
        except FileInUseError:
            logger.info("not removing the partial files of %s: in use", target)
            continue
        except PathError as error:
            logger.warning("not removing the partial files of %s: %s", target, error)
            continue
        lock = lock_path(target)
        if lock in paths and not lock.exists():
            removed.append(lock)  # removed on release
    for path in removed:
        logger.info("removed %s", path)
    return sorted(removed)
