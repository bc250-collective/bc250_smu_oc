import fcntl
import os
import struct
import threading
from contextlib import contextmanager
from typing import Iterator, Optional


class Bc250PciTransport:
    def __init__(self, bdf: str, use_flock: bool = True):
        self._config_path = f"/sys/bus/pci/devices/{bdf}/config"
        self._use_flock = use_flock
        self._fd: Optional[int] = None
        self._thread_lock = threading.RLock()
        self._in_transaction = False

    def open(self) -> None:
        with self._thread_lock:
            if self._fd is None:
                self._fd = os.open(self._config_path, os.O_RDWR | os.O_CLOEXEC)

    def close(self) -> None:
        with self._thread_lock:
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    @contextmanager
    def _transaction(self) -> Iterator[int]:
        with self._thread_lock:
            fd = self._fd
            if fd is None:
                raise RuntimeError("transport not opened")

            # Nested accesses share the outer flock on this file descriptor.
            if not self._use_flock or self._in_transaction:
                yield fd
                return

            fcntl.flock(fd, fcntl.LOCK_EX)
            self._in_transaction = True
            try:
                yield fd
            finally:
                self._in_transaction = False
                fcntl.flock(fd, fcntl.LOCK_UN)

    def read_config32(self, offset: int) -> int:
        with self._transaction() as fd:
            return struct.unpack("<I", os.pread(fd, 4, offset))[0]

    def write_config32(self, offset: int, value: int) -> None:
        with self._transaction() as fd:
            os.pwrite(fd, struct.pack("<I", value), offset)

    def read_smu_reg(self, reg: int) -> int:
        with self._transaction():
            self.write_config32(0xB8, reg)
            return self.read_config32(0xBC)

    def write_smu_reg(self, reg: int, value: int) -> None:
        with self._transaction():
            self.write_config32(0xB8, reg)
            self.write_config32(0xBC, value)
