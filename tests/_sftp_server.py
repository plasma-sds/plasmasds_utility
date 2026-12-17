"""A minimal SFTP server for the tests, serving files from a local directory.

Paths from the client are taken relative to that directory, like an SSH user's home.
It accepts one user with one public key, counts connections, stat requests, opened
files and directory listings, records the reads of each file, and can be told to
drop the first connections, to deny access to paths (or only opening them), to
report a larger size than a file has (which makes a download look truncated), to
drop the connection once a file has been read up to a given byte, or to call a
function before each read.

Uploads are supported like OpenSSH's server does them: writing files (opened with
the client's flags, so ``r+`` neither creates nor truncates), creating directories,
changing modes and times (``chmod``, ``utime``), ``rename`` (which refuses an
existing target),
``posix-rename@openssh.com`` (which replaces it), ``hardlink@openssh.com`` and removing
files. Each of these counts in ``operations``, can be refused with an SFTP status
through ``refused``, or can drop the connection once through ``drop``. The writes to
each file are recorded by offset; a write can drop the connection once a file is
written up to a given byte (``write_cut``), fail once with an error status while
later writes succeed (``write_fail``, leaving a gap as a full disk can), or call a
function first (``on_write``).
"""

import collections
import os
import socket
import threading

import paramiko
from paramiko import SFTPAttributes, SFTPHandle, SFTPServer, SFTPServerInterface
from paramiko.sftp import CMD_EXTENDED


class _Interface(paramiko.ServerInterface):
    def __init__(self, stub):
        self.stub = stub

    def get_allowed_auths(self, username):
        return "publickey"

    def check_auth_publickey(self, username, key):
        if username == self.stub.user and key.asbytes() == self.stub.client_key_bytes:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED


class _Handle(SFTPHandle):
    def stat(self):
        file = getattr(self, "readfile", None) or self.writefile
        attributes = SFTPAttributes.from_stat(os.fstat(file.fileno()))
        attributes.st_size += self.stub.extra_size.get(self.remote, 0)
        return attributes

    def read(self, offset, length):
        if self.stub.on_read is not None:
            self.stub.on_read(self.remote, offset)
        if getattr(self, "cut_off", False):  # requests already queued at the cut
            return paramiko.SFTP_FAILURE
        cut = self.stub.cut.get(self.remote)
        if cut is not None:
            if offset >= cut:
                del self.stub.cut[self.remote]
                self.cut_off = True
                self.stub.drop_connections()
                return paramiko.SFTP_FAILURE
            length = min(length, cut - offset)
        data = super().read(offset, length)
        if isinstance(data, bytes) and data:
            self.stub.reads[self.remote].append((offset, len(data)))
        return data

    def write(self, offset, data):
        if self.stub.on_write is not None:
            self.stub.on_write(self.remote, offset)
        if getattr(self, "cut_off", False):  # requests already queued at the cut
            return paramiko.SFTP_FAILURE
        failing = self.stub.write_fail.get(self.remote)
        if failing is not None and offset <= failing < offset + len(data):
            del self.stub.write_fail[self.remote]
            return paramiko.SFTP_FAILURE  # nothing written; later writes go on
        cut = self.stub.write_cut.get(self.remote)
        if cut is not None and offset + len(data) > cut:
            del self.stub.write_cut[self.remote]
            if cut > offset:
                super().write(offset, data[: cut - offset])
                self.stub.writes[self.remote].append((offset, cut - offset))
            self.cut_off = True
            self.stub.drop_connections()
            return paramiko.SFTP_FAILURE
        status = super().write(offset, data)
        if status == paramiko.SFTP_OK:
            self.stub.writes[self.remote].append((offset, len(data)))
        return status


class _Server(SFTPServer):
    """paramiko's SFTP server, with OpenSSH's hard-link extension.

    paramiko reads the extension name before it dispatches, so every extension is
    handled here; other requests go to paramiko.
    """

    def _process(self, t, request_number, msg):
        if t != CMD_EXTENDED:
            return super()._process(t, request_number, msg)
        tag = msg.get_text()
        if tag in ("hardlink@openssh.com", "posix-rename@openssh.com"):
            oldpath = msg.get_text()
            newpath = msg.get_text()
            if tag == "hardlink@openssh.com":
                status = self.server.hardlink(oldpath, newpath)
            else:
                status = self.server.posix_rename(oldpath, newpath)
        else:
            status = paramiko.SFTP_OP_UNSUPPORTED
        self._send_status(request_number, status)


class _SFTP(SFTPServerInterface):
    def __init__(self, server, *args, stub, **kwargs):
        super().__init__(server, *args, **kwargs)
        self.stub = stub

    def _local(self, path):
        return os.path.join(self.stub.root, path.lstrip("/"))

    def _fault(self, operation):
        """Count an upload operation; return the status a test asked it to fail with."""
        self.stub.operations[operation] += 1
        if operation in self.stub.drop:
            self.stub.drop.discard(operation)
            self.stub.drop_connections()
            return paramiko.SFTP_FAILURE
        return self.stub.refused.get(operation)

    def _do(self, operation, action, *paths):
        """Run action on the local paths unless the operation is refused."""
        status = self._fault(operation)
        if status is not None:
            return status
        try:
            action(*(self._local(path) for path in paths))
        except OSError as error:
            return SFTPServer.convert_errno(error.errno)
        return paramiko.SFTP_OK

    def stat(self, path):
        self.stub.stats[path] += 1
        if path in self.stub.denied:
            return paramiko.SFTP_PERMISSION_DENIED
        try:
            attributes = SFTPAttributes.from_stat(os.stat(self._local(path)))
        except OSError as error:
            return SFTPServer.convert_errno(error.errno)
        attributes.st_size += self.stub.extra_size.get(path, 0)
        return attributes

    lstat = stat

    def list_folder(self, path):
        self.stub.listings[path] += 1
        if path in self.stub.denied:
            return paramiko.SFTP_PERMISSION_DENIED
        local = self._local(path)
        try:
            names = os.listdir(local)
        except OSError as error:
            return SFTPServer.convert_errno(error.errno)
        entries = []
        for name in names:
            # Like OpenSSH: a listing describes links themselves (lstat).
            attributes = SFTPAttributes.from_stat(
                os.lstat(os.path.join(local, name)), filename=name
            )
            attributes.st_size += self.stub.extra_size.get(f"{path}/{name}", 0)
            entries.append(attributes)
        return entries

    def open(self, path, flags, attr):
        writing = flags & (os.O_WRONLY | os.O_RDWR)
        if not writing:
            self.stub.opens[path] += 1
        if path in self.stub.denied or (not writing and path in self.stub.denied_open):
            return paramiko.SFTP_PERMISSION_DENIED
        if writing:
            status = self._fault("write")
            if status is not None:
                return status
        try:
            # As OpenSSH: the client's flags, so r+ neither creates nor truncates.
            fd = os.open(self._local(path), flags | getattr(os, "O_BINARY", 0), 0o666)
        except OSError as error:
            return SFTPServer.convert_errno(error.errno)
        mode = "r+b" if flags & os.O_RDWR else "wb" if writing else "rb"
        file = os.fdopen(fd, mode)  # closed by the handle
        handle = _Handle(flags)
        handle.filename = self._local(path)
        handle.stub = self.stub
        handle.remote = path
        if writing:
            handle.writefile = file
        if not flags & os.O_WRONLY:
            handle.readfile = file
        return handle

    def mkdir(self, path, attr):
        return self._do("mkdir", os.mkdir, path)

    def chattr(self, path, attr):
        if attr.st_mtime is not None:  # a utime request
            times = (attr.st_atime, attr.st_mtime)
            status = self._do("utime", lambda local: os.utime(local, times), path)
            if status != paramiko.SFTP_OK or attr.st_mode is None:
                return status
        # The mode is recorded, because Windows can only make a file read-only.
        self.stub.modes[path] = attr.st_mode
        return self._do("chmod", lambda local: os.chmod(local, attr.st_mode), path)

    def rename(self, oldpath, newpath):
        # Like OpenSSH: link, then unlink, so an existing target is refused.
        def rename(old, new):
            os.link(old, new)
            os.unlink(old)

        return self._do("rename", rename, oldpath, newpath)

    def posix_rename(self, oldpath, newpath):
        return self._do("posix-rename", os.replace, oldpath, newpath)

    def hardlink(self, oldpath, newpath):
        return self._do("hardlink", os.link, oldpath, newpath)

    def remove(self, path):
        return self._do("remove", os.remove, path)


class StubSFTPServer:
    """An SFTP server on 127.0.0.1 serving ``root``; see the module docstring."""

    def __init__(self, root, host_key, client_key, user="data"):
        self.root = str(root)
        self.host_key = host_key
        self.client_key_bytes = client_key.asbytes()
        self.user = user
        self.connections = 0
        self.fail_connections = 0
        self.denied = set()
        self.denied_open = set()  # stat works, open is refused
        self.stats = collections.Counter()  # stat requests per path
        self.opens = collections.Counter()  # files opened for reading, per path
        self.reads = collections.defaultdict(list)  # path -> [(offset, length)]
        self.cut = {}  # path -> byte after which reading it drops the connection, once
        self.on_read = None  # called with (path, offset) before each read
        self.writes = collections.defaultdict(list)  # path -> [(offset, length)]
        self.write_cut = {}  # path -> byte at which writing drops the connection, once
        self.write_fail = {}  # path -> byte whose write fails with a status, once
        self.on_write = None  # called with (path, offset) before each write
        self.listings = collections.Counter()  # directory listings per path
        self.extra_size = {}
        self.operations = collections.Counter()  # upload operations by name
        self.refused = {}  # upload operation name -> SFTP status to answer with
        self.drop = set()  # upload operations that close the connection, once
        self.modes = {}  # path -> the mode a client set
        self._transports = []
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen()
        self.port = self._socket.getsockname()[1]
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self._socket.accept()
            except OSError:
                return  # closed
            self.connections += 1
            if self.fail_connections:
                self.fail_connections -= 1
                connection.close()
                continue
            transport = paramiko.Transport(connection)
            transport.add_server_key(self.host_key)
            transport.set_subsystem_handler("sftp", _Server, _SFTP, stub=self)
            self._transports.append(transport)
            try:
                transport.start_server(server=_Interface(self))
            except (paramiko.SSHException, EOFError, OSError):
                transport.close()

    def drop_connections(self):
        """Close every open session from the server side."""
        for transport in self._transports:
            transport.close()

    def close(self):
        self._socket.close()
        for transport in self._transports:
            transport.close()
