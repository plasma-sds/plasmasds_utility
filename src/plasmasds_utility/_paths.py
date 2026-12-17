"""Turn a data key into its local path and its location on the server.

A key is the path of a file below the client's directory, written with ``/`` on every
platform, for example ``"atomic_data/Na/rates.h5"``. The same key names the file on the
server and locally, so the local tree mirrors the server.

The key rules are the same on every platform, so a key that works for a Linux user also
works for a Windows user. Because a valid key has no ``..``, no absolute start and no
drive, every path built from it stays inside its base directory.
"""

import re
from pathlib import PurePosixPath
from urllib.parse import quote

from plasmasds_utility.exceptions import ConfigError, PathError

# Windows opens these as devices, with or without an extension: writing to them loses
# the data silently.
_DEVICE_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{n}" for n in range(1, 10)),
    *(f"LPT{n}" for n in range(1, 10)),
}
# Separators, drive and stream markers, and characters Windows does not allow in names.
_FORBIDDEN = re.compile(r'[\\:<>"|?*\x00-\x1f]')


def _invalid(key, reason):
    return PathError(f"invalid data key {key!r}: {reason}")


def windows_name_problem(name):
    """Return why Windows would mangle a file or directory name, or None.

    Used for every part of a key and for the client prefix.

    Parameters
    ----------
    name : str
        One path component.

    Returns
    -------
    str or None
        The reason, or None if the name is fine.
    """
    if name[-1] in ". ":
        return f"{name!r} ends in a dot or a space"
    if name.split(".")[0].upper() in _DEVICE_NAMES:
        return f"{name!r} is a reserved device name on Windows"
    return None


def check_key(key):
    r"""Check a data key and split it into its parts.

    Parameters
    ----------
    key : str
        A relative path with ``/`` separators, for example ``"atomic_data/Na/x.h5"``.

    Returns
    -------
    tuple of str
        The parts of the key, for example ``("atomic_data", "Na", "x.h5")``.

    Raises
    ------
    PathError
        If the key is not a string, is empty or absolute, contains ``\ : < > " | ? *``
        or a control character, or has a part that is empty, ``.``, ``..``, ends in a
        dot or a space, or is a Windows device name such as ``NUL`` or ``com1.txt``.
    """
    if not isinstance(key, str):
        raise _invalid(
            key, f"keys are strings with '/' separators, got {type(key).__name__}"
        )
    if not key:
        raise _invalid(key, "the key is empty")
    match = _FORBIDDEN.search(key)
    if match:
        raise _invalid(key, f"{match.group()!r} is not allowed")
    if key.startswith("/"):
        raise _invalid(key, "keys are relative; remove the leading '/'")
    parts = tuple(key.split("/"))
    for part in parts:
        if part in ("", ".", ".."):
            name = "an empty part" if not part else repr(part)
            raise _invalid(key, f"{name} is not allowed")
        problem = windows_name_problem(part)
        if problem:
            raise _invalid(key, f"part {problem}")
    return parts


def local_path(client_dir, key, *, private):
    """Return the local path of a data file.

    Parameters
    ----------
    client_dir : pathlib.Path
        The client directory.
    key : str
        The data key.
    private : bool
        True for the copy of private data, False for public data.

    Returns
    -------
    pathlib.Path
        ``<client_dir>/private/<key>`` or ``<client_dir>/public/<key>``.

    Raises
    ------
    PathError
        If the key is invalid (see :func:`check_key`).
    """
    parts = check_key(key)
    return client_dir.joinpath("private" if private else "public", *parts)


def private_remote(settings, prefix, key):
    """Return the SFTP path of a private data file on the server.

    Parameters
    ----------
    settings : dict
        The merged settings; ``private_root`` is used.
    prefix : str
        The client prefix.
    key : str
        The data key.

    Returns
    -------
    pathlib.PurePosixPath
        ``<private_root>/<prefix>/<key>``; relative to the SSH user's home unless
        ``private_root`` is absolute.

    Raises
    ------
    PathError
        If the key is invalid (see :func:`check_key`).
    """
    parts = check_key(key)
    return PurePosixPath(settings["private_root"], prefix, *parts)


def public_remote(settings, prefix, key):
    """Return the SFTP path of a public data file on the server, for uploads.

    Parameters
    ----------
    settings : dict
        The merged settings; ``public_root`` is used.
    prefix : str
        The client prefix.
    key : str
        The data key.

    Returns
    -------
    pathlib.PurePosixPath
        ``<public_root>/<prefix>/<key>``; relative to the SSH user's home unless
        ``public_root`` is absolute. The web server serves the same file at
        :func:`public_url`.

    Raises
    ------
    PathError
        If the key is invalid (see :func:`check_key`).
    """
    parts = check_key(key)
    return PurePosixPath(settings["public_root"], prefix, *parts)


def staging_folder(settings, remote_folder):
    """Return the folder on the server where uploads into remote_folder are staged.

    The path of ``remote_folder`` is mirrored below ``staging_root``, so the tree,
    the prefix and the folders of the key all stay apart; an absolute path is
    mirrored without its leading ``/``.

    Parameters
    ----------
    settings : dict
        The merged settings; ``staging_root`` is used.
    remote_folder : pathlib.PurePosixPath
        A folder on the server, for example ``private_html/renate-od/a``.

    Returns
    -------
    pathlib.PurePosixPath
        ``<staging_root>/<remote_folder>``.

    Raises
    ------
    PathError
        If ``remote_folder`` has a ``..`` part (from a configured root), which
        would lead out of the staging folder.
    ConfigError
        If ``staging_root`` is empty, has a ``..`` part, or the folder would be
        in ``private_root`` or ``public_root``, which the web server may serve.
        Roots are compared as written: a relative one and an absolute one are
        not compared.
    """
    parts = (
        remote_folder.parts[1:] if remote_folder.is_absolute() else remote_folder.parts
    )
    if ".." in parts:
        raise PathError(
            f"cannot stage uploads into {remote_folder}: '..' would lead out of "
            "the staging folder"
        )
    root = PurePosixPath(settings["staging_root"])
    if not root.parts or ".." in root.parts:
        raise ConfigError(
            f"staging_root must name a folder without '..', got "
            f"{settings['staging_root']!r}"
        )
    folder = root.joinpath(*parts)
    for name in ("private_root", "public_root"):
        served = PurePosixPath(settings[name])
        if folder.is_absolute() == served.is_absolute() and folder.is_relative_to(
            served
        ):
            raise ConfigError(
                f"staging_root {settings['staging_root']!r} puts staged uploads "
                f"into {name} ({settings[name]!r}); it must be outside the "
                "private and the public tree"
            )
    return folder


def staged_path(settings, remote, size, mtime_ns):
    """Return the file on the server an upload to remote is written to first.

    ``.<name>.<size>-<mtime_ns>.part`` in :func:`staging_folder` of the folder of
    remote, named after the size and modification time (in nanoseconds) of the
    local file, so the next upload of the same local file finds it, and one of a
    changed file does not.

    Parameters
    ----------
    settings : dict
        The merged settings; ``staging_root`` is used.
    remote : pathlib.PurePosixPath
        Where the file goes on the server.
    size : int
        The size of the local file in bytes.
    mtime_ns : int
        The modification time of the local file, in nanoseconds.

    Returns
    -------
    pathlib.PurePosixPath
        The staged file.

    Raises
    ------
    PathError
        As for :func:`staging_folder`.
    """
    name = f".{remote.name}.{size}-{mtime_ns}.part"
    return staging_folder(settings, remote.parent) / name


def public_url(settings, prefix, key):
    """Return the HTTPS URL of a public data file.

    Parameters
    ----------
    settings : dict
        The merged settings; ``public_url`` is used.
    prefix : str
        The client prefix.
    key : str
        The data key.

    Returns
    -------
    str
        ``<public_url>/<prefix>/<key>``, with the key percent-encoded as UTF-8 and
        its ``/`` separators kept.

    Raises
    ------
    PathError
        If the key is invalid (see :func:`check_key`).
    """
    check_key(key)
    return f"{settings['public_url'].rstrip('/')}/{quote(prefix)}/{quote(key)}"
