#!/usr/bin/env python3
"""Run filesystem tests against a mounted VTFS instance."""

import argparse
import errno
import os
from pathlib import Path
import re
import sys
import tempfile
import unittest


MAX_FILE_SIZE = 1024 * 1024


def is_vtfs_mount(path):
    device = path.stat().st_dev
    expected_device = f"{os.major(device)}:{os.minor(device)}".encode("ascii")
    expected_path = os.fsencode(path)
    mountinfo = Path("/proc/self/mountinfo").read_bytes()
    for line in mountinfo.rstrip(b"\n").split(b"\n"):
        mount, filesystem = line.split(b" - ", 1)
        fields = mount.split(b" ")
        mountpoint = re.sub(
            rb"\\([0-7]{3})", lambda match: bytes([int(match[1], 8)]), fields[4]
        )
        if (
            fields[2] == expected_device
            and mountpoint == expected_path
            and filesystem.split(b" ", 1)[0] == b"vtfs"
        ):
            return True
    return False


def write_all(fd, data):
    remaining = memoryview(data)
    while remaining:
        written = os.write(fd, remaining)
        if written == 0:
            raise OSError("write() made no progress")
        remaining = remaining[written:]


def read_all(fd):
    chunks = []
    while chunk := os.read(fd, 8192):
        chunks.append(chunk)
    return b"".join(chunks)


class VTFSChecks(unittest.TestCase):
    mountpoint = None

    def setUp(self):
        if self.mountpoint is None:
            self.skipTest("run test_mount.py with a VTFS mount point")
        area = tempfile.TemporaryDirectory(prefix="vtfs-check-", dir=self.mountpoint)
        self.addCleanup(area.cleanup)
        self.root = Path(area.name)

    def test_directories_and_lookup(self):
        nested = self.root / "one" / "two"
        with self.assertRaises(FileNotFoundError):
            nested.stat()
        nested.mkdir(parents=True)
        self.assertTrue(nested.is_dir())
        self.assertTrue((nested / "..").samefile(nested.parent))
        names = {"space & %.txt", "файл.txt", "a" * 255}
        for name in names:
            (nested / name).touch()
        self.assertEqual(set(os.listdir(nested)), names)

        with self.assertRaises(OSError) as exc:
            nested.rmdir()
        self.assertEqual(exc.exception.errno, errno.ENOTEMPTY)
        with self.assertRaises(FileExistsError):
            nested.mkdir()
        with self.assertRaises(IsADirectoryError):
            nested.unlink()
        with self.assertRaises(OSError) as exc:
            os.link(nested, self.root / "dir-link")
        self.assertEqual(exc.exception.errno, errno.EPERM)

        for name in names:
            path = nested / name
            self.assertTrue(path.is_file())
            with self.assertRaises(NotADirectoryError):
                path.rmdir()
            path.unlink()
            with self.assertRaises(FileNotFoundError):
                path.stat()
        nested.rmdir()
        nested.parent.rmdir()
        self.assertEqual(os.listdir(self.root), [])

    def test_file_io_and_offsets(self):
        path = self.root / "file.bin"
        with self.assertRaises(FileNotFoundError):
            path.open("rb")
        payload = bytes(range(256)) * 53
        with path.open("xb+") as handle:
            fd = handle.fileno()
            write_all(fd, payload)
            self.assertEqual(os.fstat(fd).st_size, len(payload))
            self.assertEqual(os.lseek(fd, 0, os.SEEK_SET), 0)
            self.assertEqual(read_all(fd), payload)
            self.assertEqual(os.read(fd, 1), b"")
            self.assertEqual(os.pread(fd, 17, 4090), payload[4090:4107])
            self.assertEqual(os.pwrite(fd, b"XYZ", 4095), 3)
            expected = payload[4094:4095] + b"XYZ" + payload[4098:4099]
            self.assertEqual(os.pread(fd, 5, 4094), expected)
        with self.assertRaises(FileExistsError):
            with path.open("xb"):
                self.fail("exclusive creation succeeded for an existing name")

        size = path.stat().st_size
        with path.open("ab", buffering=0) as handle:
            os.lseek(handle.fileno(), 0, os.SEEK_SET)
            write_all(handle.fileno(), b" END")
        self.assertEqual(path.stat().st_size, size + 4)
        with path.open("rb") as handle:
            self.assertEqual(os.pread(handle.fileno(), 4, size), b" END")
        os.utime(path)
        path.write_bytes(b"new")
        self.assertEqual(path.read_bytes(), b"new")
        self.assertEqual(path.stat().st_size, 3)

    def test_hard_links_and_unlink(self):
        path = self.root / "original"
        other = self.root / "other"
        other.mkdir()
        alias = other / "alias"
        self.assertFalse(alias.exists())
        with path.open("x+b", buffering=0) as handle:
            fd = handle.fileno()
            write_all(fd, b"before")
            os.link(path, alias)
            self.assertTrue(path.samefile(alias))
            self.assertEqual(path.stat().st_nlink, 2)
            with self.assertRaises(FileExistsError):
                os.link(path, alias)
            alias.write_bytes(b"shared")
            self.assertEqual(path.read_bytes(), b"shared")
            path.unlink()
            self.assertEqual(alias.read_bytes(), b"shared")
            self.assertEqual(alias.stat().st_nlink, 1)
            with self.assertRaises(FileNotFoundError):
                path.unlink()
            alias.unlink()
            path.write_bytes(b"new inode")
            self.assertFalse(alias.exists())
            self.assertEqual(os.fstat(fd).st_nlink, 0)
            self.assertEqual(os.pread(fd, 6, 0), b"shared")
            self.assertEqual(os.pwrite(fd, b"A", 0), 1)
            self.assertEqual(os.pread(fd, 6, 0), b"Ahared")
            self.assertEqual(path.read_bytes(), b"new inode")

    def test_file_size_limit_and_holes(self):
        path = self.root / "sparse"
        with path.open("w+b", buffering=0) as handle:
            fd = handle.fileno()
            self.assertEqual(os.pwrite(fd, b"Z", MAX_FILE_SIZE - 1), 1)
            self.assertEqual(os.fstat(fd).st_size, MAX_FILE_SIZE)
            self.assertEqual(os.pread(fd, 3, MAX_FILE_SIZE - 3), b"\0\0Z")
            self.assertEqual(os.pread(fd, 8, 0), bytes(8))
            self.assertEqual(os.pread(fd, 1, MAX_FILE_SIZE), b"")
            with self.assertRaises(OSError) as exc:
                os.pwrite(fd, b"x", MAX_FILE_SIZE)
            self.assertEqual(exc.exception.errno, errno.EFBIG)
            with self.assertRaises(OSError) as exc:
                os.ftruncate(fd, MAX_FILE_SIZE + 1)
            self.assertEqual(exc.exception.errno, errno.EFBIG)
            self.assertEqual(os.fstat(fd).st_size, MAX_FILE_SIZE)
            os.ftruncate(fd, 1)
            os.ftruncate(fd, 5)
            self.assertEqual(os.pread(fd, 6, 0), bytes(5))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mountpoint", type=Path, help="directory where VTFS is mounted")
    args = parser.parse_args()
    if sys.platform != "linux":
        parser.error("run this test inside Linux")
    try:
        mountpoint = args.mountpoint.resolve(strict=True)
        if not is_vtfs_mount(mountpoint):
            parser.error(f"{mountpoint} is not a VTFS mount point")
    except OSError as error:
        parser.error(str(error))

    VTFSChecks.mountpoint = mountpoint
    checks = unittest.defaultTestLoader.loadTestsFromTestCase(VTFSChecks)
    result = unittest.TextTestRunner(verbosity=2).run(checks)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    raise SystemExit(main())
