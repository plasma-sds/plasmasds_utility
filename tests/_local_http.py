"""A threading HTTP server for tests that binds without a name lookup."""

import socketserver
from http.server import ThreadingHTTPServer


class LocalHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse DNS lookup of its address.

    ``HTTPServer.server_bind`` calls ``socket.getfqdn``, which can take seconds
    on Windows runners; the tests start a server for each test.
    """

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
