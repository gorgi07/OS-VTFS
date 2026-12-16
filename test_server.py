"""Protocol and persistence tests. Run with python3 -m unittest -v test_server."""

import concurrent.futures
import http.client
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.parse import urlencode

from server import Code, ENTRY, MAX_FILE_SIZE, MAX_IO_SIZE, NODE, ROOT_INO, STATUS, Server


class ServerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "vtfs.sqlite"
        self.server = None
        self.start_server()
        self.addCleanup(self.stop_server)

    def start_server(self):
        ready = concurrent.futures.Future()

        def serve():
            try:
                with Server(("127.0.0.1", 0), self.db) as server:
                    ready.set_result(server)
                    server.serve_forever(poll_interval=0.01)
            except Exception as error:
                if ready.done():
                    raise
                ready.set_exception(error)

        self.thread = threading.Thread(target=serve, daemon=True)
        self.thread.start()
        self.server = ready.result(timeout=5)

    def stop_server(self):
        if self.server is not None:
            self.server.shutdown()
            self.thread.join()
            self.server = None

    def request(self, method, *, token="example", body=b"", code=0, **params):
        if isinstance(params.get("name"), bytes):
            params["name"] = params["name"].hex()
        query = urlencode({"token": token, **params})
        conn = http.client.HTTPConnection(*self.server.server_address, timeout=5)
        try:
            conn.request("POST", f"/api/{method}?{query}", body)
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            data = response.read()
            self.assertEqual(int(response.headers["Content-Length"]), len(data))
        finally:
            conn.close()
        self.assertEqual(STATUS.unpack_from(data), (code,))
        if code:
            self.assertEqual(len(data), STATUS.size)
        return data[STATUS.size:]

    def stat_node(self, ino, **params):
        return NODE.unpack(self.request("stat", ino=ino, **params))

    def create(self, name=b"file", *, parent=ROOT_INO):
        return NODE.unpack(self.request("create", parent=parent, name=name, mode=0o640))

    def test_namespace_and_directory_listing(self):
        self.assertEqual(self.stat_node(ROOT_INO), (ROOT_INO, 0, stat.S_IFDIR | 0o777, 2))
        directory, _, _, nlink = NODE.unpack(
            self.request("mkdir", parent=ROOT_INO, name=b"d", mode=0o750)
        )
        self.assertEqual(nlink, 2)
        self.assertEqual(self.stat_node(ROOT_INO)[3], 3)
        name = b"\xff &%?+"
        ino, _, mode, _ = self.create(name, parent=directory)
        payload = self.request("list", parent=directory, after=0)
        cookie, listed_ino, listed_mode, length = ENTRY.unpack_from(payload)
        self.assertGreater(cookie, 0)
        self.assertEqual((listed_ino, listed_mode, length), (ino, mode, len(name)))
        self.assertEqual(payload[ENTRY.size:], name)
        self.assertEqual(self.request("list", parent=directory, after=cookie), b"")
        self.assertEqual(
            NODE.unpack(self.request("lookup", parent=directory, name=name)),
            (ino, 0, stat.S_IFREG | 0o640, 1),
        )
        self.request("rmdir", parent=ROOT_INO, name=b"d", code=Code.ENOTEMPTY)
        self.request("unlink", parent=ROOT_INO, name=b"d", code=Code.EISDIR)
        self.request("rmdir", parent=directory, name=name, code=Code.ENOTDIR)
        self.request("lookup", parent=ROOT_INO, name=b"d", token="other", code=Code.ENOENT)
        self.request("unlink", parent=directory, name=name)
        self.create(b"new", parent=directory)
        next_entry = self.request("list", parent=directory, after=cookie)
        self.assertGreater(ENTRY.unpack_from(next_entry)[0], cookie)
        self.request("unlink", parent=directory, name=b"new")
        self.request("rmdir", parent=ROOT_INO, name=b"d")
        self.assertEqual(self.stat_node(ROOT_INO)[3], 2)

    def test_binary_content_offsets_links_and_restart(self):
        ino, _, _, _ = self.create()
        data = bytes(range(128))
        self.assertEqual(self.request("write", ino=ino, offset=3, body=data), b"")
        self.assertEqual(self.request("read", ino=ino, offset=1, length=200), b"\0\0" + data)
        self.assertEqual(self.request("read", ino=ino, offset=200, length=1), b"")
        self.assertEqual(self.stat_node(ino)[1], len(data) + 3)
        entry = self.request("link", parent=ROOT_INO, name=b"alias", ino=ino)
        self.assertEqual((NODE.unpack(entry)[0], NODE.unpack(entry)[3]), (ino, 2))
        self.request("unlink", parent=ROOT_INO, name=b"file")
        self.request("write", ino=ino, offset=3, body=b"XYZ")
        self.request("truncate", ino=ino, size=6)
        self.request("truncate", ino=ino, size=7)
        self.stop_server()
        self.start_server()
        entry = self.request("lookup", parent=ROOT_INO, name=b"alias")
        self.assertEqual((NODE.unpack(entry)[0], NODE.unpack(entry)[3]), (ino, 1))
        self.assertEqual(self.request("read", ino=ino, offset=0, length=100), b"\0\0\0XYZ\0")
        self.request("unlink", parent=ROOT_INO, name=b"alias")
        self.assertEqual(self.stat_node(ino)[3], 0)
        self.assertEqual(self.request("read", ino=ino, offset=3, length=3), b"XYZ")
        self.request("write", ino=ino, offset=3, body=b"123")
        self.assertEqual(self.request("read", ino=ino, offset=3, length=3), b"123")
        self.stop_server()
        self.start_server()
        self.request("stat", ino=ino, code=Code.ENOENT)
        self.assertGreater(self.create()[0], ino)

    def test_input_validation_and_size_limit(self):
        ino, _, _, _ = self.create()
        self.request("create", parent=ROOT_INO, name=b"file", mode=0o600, code=Code.EEXIST)
        self.request("stat", ino=ROOT_INO, token="invalid token", code=Code.EACCES)
        self.request("stat", ino=-1, code=Code.EINVAL)
        self.request("stat", ino=1 << 63, code=Code.EINVAL)
        self.request("create", parent=ROOT_INO, name=b"x" * 256, mode=0, code=Code.ENAMETOOLONG)
        for name in (b"", b"bad/name", b"\0", b".", b"..", "x1"):
            self.request("create", parent=ROOT_INO, name=name, mode=0, code=Code.EINVAL)
        self.request("read", ino=ino, offset=0, length=MAX_IO_SIZE + 1, code=Code.EINVAL)
        self.request("write", ino=ino, offset=0, body=b"x" * (MAX_IO_SIZE + 1), code=Code.EINVAL)
        self.request("write", ino=ino, offset=MAX_FILE_SIZE, body=b"x", code=Code.EFBIG)
        self.request("truncate", ino=ino, size=MAX_FILE_SIZE + 1, code=Code.EFBIG)
        self.request("write", ino=ino, offset=MAX_FILE_SIZE - 1, body=b"x")
        self.assertEqual(self.stat_node(ino)[1], MAX_FILE_SIZE)
        self.assertEqual(self.request("read", ino=ino, offset=MAX_FILE_SIZE - 2, length=8), b"\0x")


if __name__ == "__main__":
    unittest.main()
