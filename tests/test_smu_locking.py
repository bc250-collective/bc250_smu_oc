import fcntl
import struct
import tempfile
import unittest
from contextlib import ExitStack
from unittest.mock import Mock, call, patch

from bc250_smu import Bc250PciTransport, Bc250Smu
from bc250_smu.api import DEFAULT_QUEUE_ADDRS


class SmuLockingTests(unittest.TestCase):
    def setUp(self):
        resources = ExitStack()
        self.addCleanup(resources.close)
        self.config = resources.enter_context(tempfile.TemporaryFile())
        self.calls = Mock()
        self.calls.flock.side_effect = fcntl.flock
        self.calls.pwrite.return_value = 4
        resources.enter_context(patch("bc250_smu.transport.fcntl.flock", self.calls.flock))
        resources.enter_context(patch("bc250_smu.transport.os.pread", self.calls.pread))
        resources.enter_context(patch("bc250_smu.transport.os.pwrite", self.calls.pwrite))

    def open_transport(self, **kwargs):
        transport = Bc250PciTransport("0000:00:00.0", **kwargs)
        # Open a fresh description of the temporary file for the transport.
        transport._config_path = f"/proc/self/fd/{self.config.fileno()}"
        transport.open()
        self.addCleanup(transport.close)
        return transport

    def assert_locked_accesses(self, transport, *accesses):
        fd = transport._fd
        self.assertEqual(self.calls.mock_calls, [
            call.flock(fd, fcntl.LOCK_EX),
            *accesses,
            call.flock(fd, fcntl.LOCK_UN),
        ])

    def test_smn_read_and_write_lock_the_address_and_data_together(self):
        transport = self.open_transport()
        fd = transport._fd
        addr, value = struct.pack("<I", 0x1234), struct.pack("<I", 0x5678)
        self.calls.pread.return_value = value

        self.assertEqual(transport.read_smu_reg(0x1234), 0x5678)
        self.assert_locked_accesses(transport, call.pwrite(fd, addr, 0xB8), call.pread(fd, 4, 0xBC))

        self.calls.reset_mock()
        transport.write_smu_reg(0x1234, 0x5678)
        self.assert_locked_accesses(transport, call.pwrite(fd, addr, 0xB8), call.pwrite(fd, value, 0xBC))

    def test_mailbox_lock_covers_command_polling_and_reply(self):
        transport = self.open_transport()
        fd = transport._fd
        cmd, rsp, arg = DEFAULT_QUEUE_ADDRS[3]
        self.calls.pread.side_effect = [struct.pack("<I", value) for value in (0, 1, 124)]

        with patch("bc250_smu.api.Bc250PciTransport", return_value=transport) as factory:
            smu = Bc250Smu()
        factory.assert_called_once_with(bdf="0000:00:00.0", use_flock=True)

        self.assertTrue(smu.check_test_message())
        self.assert_locked_accesses(
            transport,
            call.pwrite(fd, struct.pack("<I", rsp), 0xB8),
            call.pwrite(fd, struct.pack("<I", 0), 0xBC),
            call.pwrite(fd, struct.pack("<I", arg), 0xB8),
            call.pwrite(fd, struct.pack("<I", 123), 0xBC),
            call.pwrite(fd, struct.pack("<I", arg + 4), 0xB8),
            call.pwrite(fd, struct.pack("<I", 0), 0xBC),
            call.pwrite(fd, struct.pack("<I", cmd), 0xB8),
            call.pwrite(fd, struct.pack("<I", 1), 0xBC),
            call.pwrite(fd, struct.pack("<I", rsp), 0xB8),
            call.pread(fd, 4, 0xBC),
            call.pwrite(fd, struct.pack("<I", rsp), 0xB8),
            call.pread(fd, 4, 0xBC),
            call.pwrite(fd, struct.pack("<I", arg), 0xB8),
            call.pread(fd, 4, 0xBC),
        )

    def test_pci_read_failure_releases_the_outer_lock(self):
        transport = self.open_transport()
        fd = transport._fd
        self.calls.pread.side_effect = OSError("read failed")

        with self.assertRaisesRegex(OSError, "read failed"):
            transport.read_smu_reg(0x1234)

        self.assert_locked_accesses(
            transport,
            call.pwrite(fd, struct.pack("<I", 0x1234), 0xB8),
            call.pread(fd, 4, 0xBC),
        )
        fcntl.flock(self.config.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_raw_send_holds_one_lock_through_the_poll_limit(self):
        transport = self.open_transport()
        self.calls.pread.return_value = struct.pack("<I", 0)
        with patch("bc250_smu.api.Bc250PciTransport", return_value=transport):
            smu = Bc250Smu(timeout=2)

        self.assertEqual(smu.raw_send(3, 1), 0)
        self.assertEqual(self.calls.pread.call_count, 2)
        self.assertEqual(self.calls.mock_calls[0], call.flock(transport._fd, fcntl.LOCK_EX))
        self.assertEqual(self.calls.mock_calls[-1], call.flock(transport._fd, fcntl.LOCK_UN))
        self.assertEqual(self.calls.flock.call_count, 2)

    def test_file_lock_can_be_disabled(self):
        transport = self.open_transport(use_flock=False)
        self.calls.pread.return_value = struct.pack("<I", 42)

        self.assertEqual(transport.read_smu_reg(0x1234), 42)
        self.calls.flock.assert_not_called()
