"""A TCP proxy before a real store that breaks connections on purpose. Apps under test import it too."""

from __future__ import annotations

import socket
import ssl
import struct
import threading


def _end_of_row(chunk: bytes, n: int) -> int:
    """Where row `n` of a PostgreSQL answer ends in the chunk, 0 when the chunk has no row after it."""
    seen = end = at = 0
    while at + 5 <= len(chunk):
        size = 1 + struct.unpack(">i", chunk[at + 1:at + 5])[0]
        if chunk[at:at + 1] == b"D":
            if seen == n:
                return end
            seen += 1
            end = at + size
        at += size
    return 0


def _shut(sock: socket.socket, reset: bool) -> None:
    try:
        if reset:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            # a pending recv of the other thread keeps the socket open until it is shut down
            sock.close()
        else:
            sock.shutdown(socket.SHUT_RDWR)
            sock.close()
    except OSError:
        pass


def server_side(tls: str | None):
    """What a server does with a taken connection: nothing, or TLS with the key and certificate in a file."""
    if tls is None:
        return lambda conn: conn
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(tls)
    return lambda conn: context.wrap_socket(conn, server_side=True)


class _Pair:
    def __init__(self, client: socket.socket, store: socket.socket) -> None:
        self.client, self.store = client, store
        self.lock, self.ended = threading.Lock(), False
        self.silent = False

    def end(self, how: str) -> None:
        with self.lock:
            if self.ended:
                return
            self.ended = True
        _shut(self.client, how == "reset")
        _shut(self.store, False)


class Proxy:
    """`hits` counts how often an armed text broke a connection, `taken` the connections so far."""

    def __init__(self, host: str, port: int, tls: str | None = None) -> None:
        self.target = (host, port)
        self.secured = 0  # connections that asked for TLS inside the protocol of PostgreSQL
        self._secure = server_side(tls) if tls else None
        self.hits = self.taken = 0
        self.cuts: list[str] = []  # for each next read of a feed: "drop" before it passes, "cut" in its answer after the first row
        self.break_after_row = 0  # the next PostgreSQL answer with more rows passes up to the end of that row
        self.seen = None  # called with ("client" | "store", chunk) for every chunk on its way
        self._down = False
        self._armed: dict | None = None
        self._open = threading.Event()
        self._open.set()
        self._pairs: set[_Pair] = set()
        self._listener = socket.create_server(("127.0.0.1", 0), backlog=128)
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            self.taken += 1
            if self._down:
                _shut(client, True)
                continue
            try:
                store = socket.create_connection(self.target)
            except OSError:
                _shut(client, True)
                continue
            if self._secure is not None:
                client.recv(8)
                client.sendall(b"S")
                client = self._secure(client)
                self.secured += 1
            for sock in (client, store):
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.settimeout(0.5)
            pair = _Pair(client, store)
            self._pairs.add(pair)
            threading.Thread(target=self._pass, args=(pair, "client", client, store), daemon=True).start()
            threading.Thread(target=self._pass, args=(pair, "store", store, client), daemon=True).start()

    def _pass(self, pair: _Pair, side: str, source: socket.socket, to: socket.socket) -> None:
        try:
            while not pair.ended:
                try:
                    chunk = source.recv(65536)
                except TimeoutError:
                    continue
                if not chunk:
                    break
                if pair.silent:
                    continue
                self._open.wait()
                if self.seen is not None:
                    self.seen(side, chunk)
                if side == "client" and self.cuts and b"WITH RECURSIVE head" in chunk:
                    self.hits += 1
                    if self.cuts.pop(0) == "drop":
                        break
                    self.break_after_row = 1
                    self.hits -= 1
                rows = _end_of_row(chunk, self.break_after_row) if side == "store" and self.break_after_row else 0
                if rows:
                    self.hits += 1
                    self.break_after_row = 0
                    to.sendall(chunk[:rows])
                    break
                armed = self._armed
                if armed is not None and armed["side"] == side and armed["text"] in chunk:
                    self.hits += 1
                    armed["times"] -= 1
                    if armed["times"] <= 0:
                        self._armed = None
                    pair.end(armed["how"])
                    break
                self._send(pair, to, chunk)
        except OSError:
            pair.end("reset")
        finally:
            pair.end("close")
            self._pairs.discard(pair)

    @staticmethod
    def _send(pair: _Pair, to: socket.socket, chunk: bytes) -> None:
        left = memoryview(chunk)
        while left and not pair.ended:
            try:
                left = left[to.send(left):]
            except TimeoutError:
                continue

    def arm(self, text: str, how: str = "reset", times: int = 1, side: str = "client") -> None:
        """The next `times` connections on which `side` sends `text` break there, and the text does not pass."""
        self._armed = {"text": text.encode(), "how": how, "times": times, "side": side}

    def disarm(self) -> None:
        self._armed = None

    def freeze(self) -> None:
        """Connections stay open and no byte passes until `thaw`."""
        self._open.clear()

    def thaw(self) -> None:
        self._open.set()

    def silence(self) -> None:
        """The connections open now stay open and pass no byte any more; new ones work."""
        for pair in list(self._pairs):
            pair.silent = True

    def cut(self) -> None:
        """Every open connection is reset."""
        for pair in list(self._pairs):
            pair.end("reset")

    def sever(self) -> None:
        """The store is out of reach until `restore`."""
        self._down = True
        self.cut()

    def restore(self) -> None:
        self._down = False
