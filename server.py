#!/usr/bin/env python3
"""HTTP and SQLite storage for the VTFS kernel module."""

import argparse
import re
import sqlite3
import stat
import struct
from enum import IntEnum
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit


ROOT_INO = 1000
MAX_FILE_SIZE = 1024 * 1024
MAX_IO_SIZE = 4096
MAX_SQLITE_INT = (1 << 63) - 1
NODE = struct.Struct("<QQII")
ENTRY = struct.Struct("<QQII")
STATUS = struct.Struct("<q")
TOKEN = re.compile(r"[A-Za-z0-9_-]{1,64}")
DECIMAL = re.compile(r"[0-9]{1,19}")
HEX_NAME = re.compile(r"(?:[a-fA-F0-9]{2})+")


class Code(IntEnum):
    # Protocol values are Linux errno numbers on every server platform.
    ENOENT = 2
    EIO = 5
    EACCES = 13
    EEXIST = 17
    ENOTDIR = 20
    EISDIR = 21
    EINVAL = 22
    EFBIG = 27
    ENAMETOOLONG = 36
    ENOTEMPTY = 39
    ENOSYS = 38


class FsError(Exception):
    def __init__(self, code):
        super().__init__(code.name)
        self.code = code


SCHEMA = """
CREATE TABLE IF NOT EXISTS trees (
    token TEXT PRIMARY KEY,
    next_ino INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS nodes (
    token TEXT NOT NULL REFERENCES trees(token),
    ino INTEGER NOT NULL,
    mode INTEGER NOT NULL,
    nlink INTEGER NOT NULL,
    data BLOB NOT NULL DEFAULT X'',
    PRIMARY KEY (token, ino)
);
CREATE TABLE IF NOT EXISTS entries (
    cookie INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL,
    parent INTEGER NOT NULL,
    name BLOB NOT NULL,
    ino INTEGER NOT NULL,
    UNIQUE (token, parent, name),
    FOREIGN KEY (token, parent) REFERENCES nodes(token, ino),
    FOREIGN KEY (token, ino) REFERENCES nodes(token, ino)
);
CREATE INDEX IF NOT EXISTS entries_by_cookie ON entries(token, parent, cookie);
"""


def parse_number(value):
    if not DECIMAL.fullmatch(value) or int(value) > MAX_SQLITE_INT:
        raise FsError(Code.EINVAL)
    return int(value)


def parse_name(value):
    if len(value) > 510:
        raise FsError(Code.ENAMETOOLONG)
    if not HEX_NAME.fullmatch(value):
        raise FsError(Code.EINVAL)
    name = bytes.fromhex(value)
    if name in (b".", b"..") or b"/" in name or b"\0" in name:
        raise FsError(Code.EINVAL)
    return name


class Storage:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript(SCHEMA)
        # A server restart ends the lifetime of descriptors for orphaned files.
        with self.db:
            self.db.execute("DELETE FROM nodes WHERE nlink = 0")

    def close(self):
        self.db.close()

    def call(self, operation, token, args, data):
        with self.db:
            new_tree = self.db.execute(
                "INSERT OR IGNORE INTO trees (token, next_ino) VALUES (?, ?)",
                (token, ROOT_INO + 1),
            )
            if new_tree.rowcount:
                self.db.execute(
                    "INSERT INTO nodes (token, ino, mode, nlink) VALUES (?, ?, ?, 2)",
                    (token, ROOT_INO, stat.S_IFDIR | 0o777),
                )
            fn = getattr(self, operation)
            return fn(token, *args, data) if operation == "write" else fn(token, *args)

    def node(self, token, ino):
        node = self.db.execute(
            "SELECT ino, length(data), mode, nlink FROM nodes WHERE token = ? AND ino = ?",
            (token, ino),
        ).fetchone()
        if node is None:
            raise FsError(Code.ENOENT)
        return node

    def directory(self, token, ino, *, live=False):
        node = self.node(token, ino)
        if not stat.S_ISDIR(node[2]):
            raise FsError(Code.ENOTDIR)
        if live and node[3] == 0:
            raise FsError(Code.ENOENT)
        return node

    def file(self, token, ino):
        node = self.node(token, ino)
        if not stat.S_ISREG(node[2]):
            raise FsError(Code.EISDIR)
        return node

    def stat(self, token, ino):
        return NODE.pack(*self.node(token, ino))

    def entry(self, token, parent, name):
        row = self.db.execute(
            "SELECT ino FROM entries WHERE token = ? AND parent = ? AND name = ?",
            (token, parent, name),
        ).fetchone()
        return row[0] if row is not None else None

    def lookup(self, token, parent, name):
        self.directory(token, parent)
        ino = self.entry(token, parent, name)
        if ino is None:
            raise FsError(Code.ENOENT)
        return self.stat(token, ino)

    def list(self, token, parent, after):
        self.directory(token, parent)
        row = self.db.execute(
            """
            SELECT e.cookie, e.ino, n.mode, e.name
            FROM entries e JOIN nodes n ON e.token = n.token AND e.ino = n.ino
            WHERE e.token = ? AND e.parent = ? AND e.cookie > ?
            ORDER BY e.cookie LIMIT 1
            """,
            (token, parent, after),
        ).fetchone()
        if row is None:
            return b""
        cookie, ino, mode, name = row
        return ENTRY.pack(cookie, ino, mode, len(name)) + name

    def add_entry(self, token, parent, name, ino):
        self.db.execute(
            "INSERT INTO entries (token, parent, name, ino) VALUES (?, ?, ?, ?)",
            (token, parent, name, ino),
        )

    def update_nlink(self, token, ino, delta):
        self.db.execute(
            "UPDATE nodes SET nlink = nlink + ? WHERE token = ? AND ino = ?",
            (delta, token, ino),
        )

    def check_available(self, token, parent, name):
        self.directory(token, parent, live=True)
        if self.entry(token, parent, name) is not None:
            raise FsError(Code.EEXIST)

    def add_node(self, token, parent, name, mode, kind):
        self.check_available(token, parent, name)
        if mode > 0o7777:
            raise FsError(Code.EINVAL)
        ino, = self.db.execute(
            "SELECT next_ino FROM trees WHERE token = ?", (token,)
        ).fetchone()
        self.db.execute("UPDATE trees SET next_ino = ? WHERE token = ?", (ino + 1, token))
        is_directory = kind == stat.S_IFDIR
        self.db.execute(
            "INSERT INTO nodes (token, ino, mode, nlink) VALUES (?, ?, ?, ?)",
            (token, ino, mode | kind, 2 if is_directory else 1),
        )
        self.add_entry(token, parent, name, ino)
        if is_directory:
            self.update_nlink(token, parent, 1)
        return self.stat(token, ino)

    def create(self, token, parent, name, mode):
        return self.add_node(token, parent, name, mode, stat.S_IFREG)

    def mkdir(self, token, parent, name, mode):
        return self.add_node(token, parent, name, mode, stat.S_IFDIR)

    def link(self, token, parent, name, ino):
        self.check_available(token, parent, name)
        node = self.file(token, ino)
        if node[3] == 0:
            raise FsError(Code.ENOENT)
        self.add_entry(token, parent, name, ino)
        self.update_nlink(token, ino, 1)
        return self.stat(token, ino)

    def remove_entry(self, token, parent, name, is_directory):
        self.directory(token, parent, live=True)
        ino = self.entry(token, parent, name)
        if ino is None:
            raise FsError(Code.ENOENT)
        if is_directory:
            self.directory(token, ino)
            if self.db.execute(
                "SELECT 1 FROM entries WHERE token = ? AND parent = ? LIMIT 1", (token, ino)
            ).fetchone():
                raise FsError(Code.ENOTEMPTY)
            self.update_nlink(token, parent, -1)
        else:
            self.file(token, ino)
        self.db.execute(
            "DELETE FROM entries WHERE token = ? AND parent = ? AND name = ?",
            (token, parent, name),
        )
        self.update_nlink(token, ino, -2 if is_directory else -1)
        return b""

    def unlink(self, token, parent, name):
        return self.remove_entry(token, parent, name, False)

    def rmdir(self, token, parent, name):
        return self.remove_entry(token, parent, name, True)

    def read(self, token, ino, offset, length):
        _, size, _, _ = self.file(token, ino)
        if length > MAX_IO_SIZE:
            raise FsError(Code.EINVAL)
        if offset >= size:
            return b""
        data, = self.db.execute(
            "SELECT substr(data, ?, ?) FROM nodes WHERE token = ? AND ino = ?",
            (offset + 1, length, token, ino),
        ).fetchone()
        return data

    def write(self, token, ino, offset, data):
        self.file(token, ino)
        end = offset + len(data)
        if end > MAX_FILE_SIZE:
            raise FsError(Code.EFBIG)
        if data:
            old, = self.db.execute(
                "SELECT data FROM nodes WHERE token = ? AND ino = ?", (token, ino)
            ).fetchone()
            updated = old[:offset].ljust(offset, b"\0") + data + old[end:]
            self.set_data(token, ino, updated)
        return b""

    def truncate(self, token, ino, size):
        self.file(token, ino)
        if size > MAX_FILE_SIZE:
            raise FsError(Code.EFBIG)
        old, = self.db.execute(
            "SELECT data FROM nodes WHERE token = ? AND ino = ?", (token, ino)
        ).fetchone()
        self.set_data(token, ino, old[:size].ljust(size, b"\0"))
        return b""

    def set_data(self, token, ino, data):
        self.db.execute("UPDATE nodes SET data = ? WHERE token = ? AND ino = ?", (data, token, ino))


OPERATIONS = {
    "stat": ("ino",),
    "lookup": ("parent", "name"),
    "list": ("parent", "after"),
    "create": ("parent", "name", "mode"),
    "mkdir": ("parent", "name", "mode"),
    "link": ("parent", "name", "ino"),
    "unlink": ("parent", "name"),
    "rmdir": ("parent", "name"),
    "read": ("ino", "offset", "length"),
    "write": ("ino", "offset"),
    "truncate": ("ino", "size"),
}


class Handler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def dispatch(self):
        if len(self.path) > 2048 or self.headers.get("Transfer-Encoding"):
            raise FsError(Code.EINVAL)
        try:
            path = urlsplit(self.path)
            query = parse_qs(path.query, keep_blank_values=True, max_num_fields=4)
        except ValueError:
            raise FsError(Code.EINVAL) from None
        method = path.path.removeprefix("/api/")
        if not path.path.startswith("/api/") or method not in OPERATIONS:
            raise FsError(Code.ENOSYS)
        token, *other_tokens = query.pop("token", [""])
        if other_tokens or not TOKEN.fullmatch(token):
            raise FsError(Code.EACCES)
        parameters = OPERATIONS[method]
        if query.keys() != set(parameters) or any(len(values) != 1 for values in query.values()):
            raise FsError(Code.EINVAL)
        args = [
            (parse_name if key == "name" else parse_number)(query[key][0])
            for key in parameters
        ]
        lengths = self.headers.get_all("Content-Length", ["0"])
        if len(lengths) != 1:
            raise FsError(Code.EINVAL)
        length = parse_number(lengths[0])
        if length > (MAX_IO_SIZE if method == "write" else 0):
            raise FsError(Code.EINVAL)
        data = self.rfile.read(length)
        if len(data) != length:
            raise FsError(Code.EINVAL)
        return self.server.storage.call(method, token, args, data)

    def do_POST(self):
        try:
            status, payload = 0, self.dispatch()
        except FsError as error:
            status, payload = error.code, b""
        except sqlite3.Error:
            status, payload = Code.EIO, b""
        except OSError:
            return
        try:
            body = STATUS.pack(status) + payload
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            pass

    def log_message(self, _format, *args):
        # The request target contains the token.
        pass


class Server(HTTPServer):
    def __init__(self, address, db_path):
        super().__init__(address, Handler)
        try:
            self.storage = Storage(db_path)
        except Exception:
            super().server_close()
            raise

    def server_close(self):
        try:
            self.storage.close()
        finally:
            super().server_close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="vtfs.db")
    args = parser.parse_args()
    with Server((args.host, args.port), args.db) as server:
        host, port = server.server_address
        print(f"VTFS listening on {host}:{port}, database {args.db}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
