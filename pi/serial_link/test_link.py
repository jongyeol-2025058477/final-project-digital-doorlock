import asyncio
import sys
import threading
import unittest
from datetime import timezone
from queue import Empty, Queue
from types import SimpleNamespace
from unittest.mock import Mock, patch

from pi.serial_link import SerialLink, State
from pi.serial_link.protocol import LineReceiver


_WAIT = 3


class MockPort:
    """A bidirectional byte stream with pySerial-style reads and I/O failures."""

    def __init__(self):
        self.timeout = 0.05
        self.write_timeout = 1
        self.writes = Queue()
        self.closed = threading.Event()
        self._condition = threading.Condition()
        self._incoming = bytearray()
        self._disconnected = False
        self.short_write = False

    @property
    def in_waiting(self):
        with self._condition:
            return len(self._incoming)

    def read(self, size):
        with self._condition:
            self._condition.wait_for(
                lambda: self._incoming or self._disconnected, self.timeout,
            )
            if self._disconnected:
                raise OSError("USB disconnected")
            data = bytes(self._incoming[:size])
            del self._incoming[:size]
            self._condition.notify_all()
            return data

    def write(self, data):
        if self.short_write:
            self.writes.put(data[:5])
            return 5
        self.writes.put(data)
        return len(data)

    def close(self):
        self.closed.set()

    def disconnect(self):
        with self._condition:
            self._disconnected = True
            self._condition.notify_all()

    def feed(self, data):
        with self._condition:
            self._incoming.extend(data.encode("ascii"))
            self._condition.notify_all()

    def wait_until_drained(self):
        with self._condition:
            return self._condition.wait_for(lambda: not self._incoming, _WAIT)


class ProtocolTest(unittest.TestCase):
    def test_split_frames_crlf_and_multiple_lines(self):
        receiver = LineReceiver()
        self.assertEqual(list(receiver.feed(b"EVENT KEY")), [])
        replies = list(receiver.feed(b"PAD UNLOCKED\r\nBOOT\n"))
        self.assertEqual([reply.kind for reply in replies], ["KEYPAD", "BOOT"])
        self.assertEqual(replies[0].frame, "EVENT KEYPAD UNLOCKED")

    def test_ignore_invalid_ascii_tokens_spacing_length_and_sequence(self):
        session = b"123456789ABCDEFF:"
        seq0 = session + b"00000000"
        seq1 = session + b"00000001"
        invalid = [
            b"", b"\xff", b" BOOT", b"BOOT\r\r", b"BOOT ",
            b"X" * 64 + b"BOOT",
            b"OK " + seq0 + b" LOCKED CHANGED",
            b"OK  " + seq1 + b" LOCKED CHANGED",
            b"OK " + seq1.lower() + b" LOCKED CHANGED",
            b"OK " + seq1 + b" LOCKED",
            b"STATE " + seq1 + b" LOCKED",
            b"STATE " + seq0 + b" LOCKED CHANGED",
            b"ERR " + seq1 + b" OTHER",
            b"ERR " + seq1 + b" UNSYNC UNCHANGED",
            b"ERR " + seq0 + b" UNSYNC",
        ]
        receiver = LineReceiver()
        self.assertEqual(list(receiver.feed(b"\n".join(invalid) + b"\n")), [])
        self.assertEqual([reply.kind for reply in receiver.feed(b"BOOT\n")], ["BOOT"])


class SerialLinkTest(unittest.TestCase):
    def setUp(self):
        self.port = MockPort()
        self.ports = Queue()
        self.ports.put(self.port)

        def open_port():
            try:
                return self.ports.get_nowait()
            except Empty:
                raise OSError("USB unavailable") from None

        self.link = SerialLink(serial_factory=open_port, reply_timeout=0.25, retry_interval=0.04)
        self.addCleanup(self.link.close)
        self.link.start()

    def event(self):
        return self.link.events.get(timeout=_WAIT)

    def get_rid(self, port=None):
        port = self.port if port is None else port
        probe = port.writes.get(timeout=_WAIT).decode("ascii")
        self.assertRegex(probe, r"^!\nGET [0-9A-F]{16}:00000000\n\Z")
        return probe.split()[2]

    def synchronize(self, port=None, state=State.LOCKED):
        port = self.port if port is None else port
        rid = self.get_rid(port)
        port.feed(f"STATE {rid} {state.value}\n")
        event = self.event()
        self.assertEqual((event.kind, event.state, event.rid), ("STATE", state, rid))
        self.assertEqual(self.link.state, state)
        self.assertEqual(event.received_at.tzinfo, timezone.utc)
        return rid

    def command(self, target, *, port=None, **kwargs):
        port = self.port if port is None else port
        future = self.link.submit(target, **kwargs)
        cmd, rid, requested = port.writes.get(timeout=_WAIT).decode("ascii").split()
        self.assertEqual(cmd, "SET")
        self.assertEqual(requested, target)
        return future, rid

    def test_matching_replies_for_unlock_lock_and_unchanged(self):
        sync_rid = self.synchronize()
        for sequence, (state, effect) in enumerate([
            ("UNLOCKED", "CHANGED"), ("LOCKED", "CHANGED"), ("LOCKED", "UNCHANGED"),
        ], 1):
            with self.subTest(state=state, effect=effect):
                saved = Mock()
                future, rid = self.command(state, before_send=saved)
                self.assertEqual(rid, f"{sync_rid[:16]}:{sequence:08X}")
                tx = f"SET {rid} {state}"
                rx = f"OK {rid} {state} {effect}"
                saved.assert_called_once_with(rid, tx)
                self.port.feed(rx + "\r\n")
                result = future.result(timeout=_WAIT)
                self.assertEqual((result.status, result.target, result.state), ("success", state, state))
                self.assertEqual((result.rid, result.effect), (rid, effect))
                self.assertEqual((result.sent_frame, result.received_frame), (tx, rx))
                event = self.event()
                self.assertEqual((event.kind, event.rid, event.effect), ("OK", rid, effect))
                self.assertEqual(result.received_at, event.received_at)
                self.assertEqual(self.link.state, state)

    def test_timeout_late_reply_and_next_command(self):
        sync_rid = self.synchronize()
        future, rid = self.command("UNLOCKED")
        partial_reply = f"OK {rid} UNLOCKED CHANGED"
        self.port.feed(partial_reply)
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error, result.state), ("unknown", "reply_timeout", None))
        self.assertIsNone(result.received_at)
        self.assertEqual(self.event().kind, "UNKNOWN")
        new_sync = self.get_rid()
        self.assertNotEqual(new_sync, sync_rid)
        self.port.feed(f"\n{partial_reply}\nSTATE {new_sync} UNLOCKED\n")
        self.assertEqual((self.event().kind, self.link.state), ("STATE", State.UNLOCKED))
        next_future, next_rid = self.command("LOCKED")
        self.assertEqual(next_rid, new_sync[:16] + ":00000001")
        self.port.feed(f"{partial_reply}\nOK {next_rid} LOCKED CHANGED\n{partial_reply}\n")
        self.assertEqual(next_future.result(timeout=_WAIT).status, "success")
        self.assertEqual(self.event().rid, next_rid)
        self.assertEqual(future.result(), result)

    def test_split_keypad_survives_same_port_resynchronization(self):
        self.synchronize()
        future, _ = self.command("UNLOCKED")
        self.port.feed("EVENT KEYPAD ")
        self.assertTrue(self.port.wait_until_drained())
        result = future.result(timeout=_WAIT)
        self.assertEqual(result.error, "reply_timeout")
        self.assertEqual(self.event().kind, "UNKNOWN")
        rid = self.get_rid()
        self.port.feed("UNLOCKED\n")
        keypad = self.event()
        self.assertEqual((keypad.kind, keypad.state, keypad.rid), ("KEYPAD", State.UNLOCKED, None))
        self.assertEqual((keypad.received_at.tzinfo, keypad.frame), (timezone.utc, "EVENT KEYPAD UNLOCKED"))
        self.assertIsNone(self.link.state)
        self.port.feed(f"STATE {rid} LOCKED\n")
        self.assertEqual(self.event().kind, "STATE")
        self.assertEqual(self.link.state, State.LOCKED)
        self.assertEqual(future.result(), result)

    def test_overlong_line_stays_discarded_across_same_port_resynchronization(self):
        self.synchronize()
        future, _ = self.command("UNLOCKED")
        self.port.feed("X" * 65)
        self.assertTrue(self.port.wait_until_drained())
        self.assertEqual(future.result(timeout=_WAIT).error, "reply_timeout")
        self.assertEqual(self.event().kind, "UNKNOWN")
        rid = self.get_rid()
        self.port.feed(f"BOOT\nSTATE {rid} LOCKED\n")
        self.assertEqual(self.event().rid, rid)

    def test_disconnect_reopen_and_next_command(self):
        previous = self.synchronize()
        future, _ = self.command("UNLOCKED")
        self.port.disconnect()
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error), ("unknown", "serial_io_error"))
        self.assertEqual(self.event().kind, "UNKNOWN")
        self.assertTrue(self.port.closed.wait(_WAIT))
        offline = self.link.submit("LOCKED").result(timeout=_WAIT)
        self.assertEqual((offline.status, offline.rid), ("unknown", None))
        replacement = MockPort()
        self.ports.put(replacement)
        sync_rid = self.synchronize(replacement, State.UNLOCKED)
        self.assertNotEqual(previous, sync_rid)
        next_future, next_rid = self.command("LOCKED", port=replacement)
        replacement.feed(f"OK {next_rid} LOCKED CHANGED\n")
        self.assertEqual(next_future.result(timeout=_WAIT).status, "success")

    def test_reopened_port_cannot_finish_old_port_partial_line(self):
        self.synchronize()
        self.port.feed("EVENT KEYPAD ")
        self.assertTrue(self.port.wait_until_drained())
        self.port.disconnect()
        self.assertEqual(self.event().kind, "UNKNOWN")
        self.assertTrue(self.port.closed.wait(_WAIT))
        replacement = MockPort()
        self.ports.put(replacement)
        rid = self.get_rid(replacement)
        replacement.feed(f"UNLOCKED\nSTATE {rid} LOCKED\n")
        self.assertEqual(self.event().kind, "STATE")
        self.assertEqual(self.link.state, State.LOCKED)

    def test_unsolicited_keypad_without_a_command(self):
        self.synchronize()
        self.port.feed("EVENT KEYPAD UNLOCKED\n")
        event = self.event()
        self.assertEqual((event.kind, event.state, event.rid), ("KEYPAD", State.UNLOCKED, None))
        self.assertEqual(event.received_at.tzinfo, timezone.utc)
        self.assertEqual(self.link.state, State.UNLOCKED)
        self.assertTrue(self.port.writes.empty())

    def test_keypad_and_unmatched_reply_do_not_finish_pending_command(self):
        self.synchronize()
        future, rid = self.command("LOCKED")
        busy = self.link.submit("UNLOCKED").result(timeout=_WAIT)
        self.assertEqual((busy.status, busy.rid), ("busy", None))
        stale_rid = rid[:16] + ":00000002"
        self.port.feed(f"OK {stale_rid} UNLOCKED CHANGED\nEVENT KEYPAD UNLOCKED\n")
        self.assertEqual(self.event().kind, "KEYPAD")
        self.assertEqual(self.link.state, State.UNLOCKED)
        self.assertFalse(future.done())
        self.port.feed(f"OK {rid} LOCKED CHANGED\n")
        self.assertEqual(future.result(timeout=_WAIT).status, "success")
        self.assertEqual(self.event().kind, "OK")
        self.assertEqual(self.link.state, State.LOCKED)

    def test_keypad_after_ok_preserves_command_result_and_event_order(self):
        self.synchronize()
        future, rid = self.command("LOCKED")
        self.port.feed(f"OK {rid} LOCKED UNCHANGED\nEVENT KEYPAD UNLOCKED\n")
        self.assertEqual(future.result(timeout=_WAIT).state, State.LOCKED)
        self.assertEqual([self.event().kind, self.event().kind], ["OK", "KEYPAD"])
        self.assertEqual(self.link.state, State.UNLOCKED)

    def test_keypad_during_sync_and_get_timeout(self):
        first_rid = self.get_rid()
        self.assertEqual(self.link.submit("LOCKED").result(timeout=_WAIT).status, "unknown")
        self.port.feed("EVENT KEYPAD UNLOCKED\n")
        self.assertEqual(self.event().kind, "KEYPAD")
        self.assertIsNone(self.link.state)
        retry_rid = self.get_rid()
        self.assertNotEqual(retry_rid, first_rid)
        self.port.feed(f"STATE {first_rid} LOCKED\nSTATE {retry_rid} UNLOCKED\n")
        self.assertEqual(self.event().rid, retry_rid)
        self.assertEqual(self.link.state, State.UNLOCKED)

    def test_boot_interrupts_command_and_requires_new_sync(self):
        previous = self.synchronize()
        future, rid = self.command("UNLOCKED")
        self.port.feed(f"BOOT\nOK {rid} UNLOCKED CHANGED\n")
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error), ("unknown", "uno_boot"))
        self.assertEqual(self.event().frame, "BOOT")
        self.assertNotEqual(self.synchronize(), previous)

    def test_buffered_boot_during_before_send_prevents_old_session_write(self):
        previous = self.synchronize()
        entered = threading.Event()
        release = threading.Event()
        prepared = []

        def record(rid, frame):
            prepared.append((rid, frame))
            entered.set()
            if not release.wait(_WAIT):
                raise TimeoutError("test did not release before_send")

        future = self.link.submit("UNLOCKED", before_send=record)
        try:
            self.assertTrue(entered.wait(_WAIT))
            self.port.feed("\n" * 300 + "BOOT\n")
        finally:
            release.set()
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error, result.sent_frame), ("unknown", "uno_boot", None))
        expected_rid = previous[:16] + ":00000001"
        self.assertEqual(prepared, [(expected_rid, f"SET {expected_rid} UNLOCKED")])
        self.assertEqual(result.rid, expected_rid)
        self.assertEqual(self.event().frame, "BOOT")
        self.assertNotEqual(self.synchronize(), previous)
        next_future, rid = self.command("UNLOCKED")
        self.port.feed(f"OK {rid} UNLOCKED CHANGED\n")
        self.assertEqual(next_future.result(timeout=_WAIT).status, "success")

    def test_rejected_and_wrong_target_replies_require_new_sync(self):
        previous = self.synchronize()
        for status, error, response in [
            ("rejected", "UNSYNC", "ERR {rid} UNSYNC"),
            ("unknown", "wrong_target", "OK {rid} LOCKED CHANGED"),
        ]:
            with self.subTest(status=status):
                future, rid = self.command("UNLOCKED")
                frame = response.format(rid=rid)
                self.port.feed(frame + "\n")
                result = future.result(timeout=_WAIT)
                self.assertEqual((result.status, result.error, result.received_frame), (status, error, frame))
                self.assertIsNone(result.state)
                self.assertEqual(self.event().kind, "UNKNOWN")
                next_sync = self.synchronize()
                self.assertNotEqual(previous, next_sync)
                previous = next_sync

    def test_short_write_is_unknown_and_link_reopens(self):
        sync_rid = self.synchronize()
        self.port.short_write = True
        future = self.link.submit("UNLOCKED")
        self.assertEqual(self.port.writes.get(timeout=_WAIT), b"SET " + sync_rid[:1].encode("ascii"))
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error, result.sent_frame), ("unknown", "serial_io_error", None))
        self.assertEqual(self.event().kind, "UNKNOWN")
        replacement = MockPort()
        self.ports.put(replacement)
        self.synchronize(replacement)

    def test_write_time_counts_against_reply_deadline(self):
        self.synchronize()
        write = self.port.write
        wait = threading.Event()

        def slow_write(data):
            written = write(data)
            if data.startswith(b"SET "):
                wait.wait(self.port.write_timeout + 0.05)
            return written

        self.port.write = slow_write
        future, rid = self.command("UNLOCKED")
        self.port.feed(f"OK {rid} UNLOCKED CHANGED\n")
        result = future.result(timeout=_WAIT)
        self.assertEqual((result.status, result.error), ("unknown", "reply_timeout"))
        self.assertEqual(result.sent_frame, f"SET {rid} UNLOCKED")
        self.assertEqual(self.event().kind, "UNKNOWN")

    def test_before_send_failure_prevents_write_and_keeps_link_ready(self):
        self.synchronize()
        record = Mock(side_effect=ValueError("database unavailable"))
        with self.assertLogs("pi.serial_link.link", "ERROR"):
            result = self.link.submit("UNLOCKED", before_send=record).result(timeout=_WAIT)
        self.assertEqual(result.error, "before_send_failed")
        self.assertIsNone(result.sent_frame)
        self.assertTrue(self.port.writes.empty())
        self.assertEqual(self.link.state, State.LOCKED)

    def test_sequence_exhaustion_synchronizes_before_reusing_sequence(self):
        previous = self.synchronize()
        with patch("pi.serial_link.link._MAX_SEQUENCE", 1):
            future, rid = self.command("UNLOCKED")
            self.port.feed(f"OK {rid} UNLOCKED CHANGED\n")
            self.assertEqual(future.result(timeout=_WAIT).status, "success")
            self.assertEqual(self.event().kind, "OK")
            self.assertEqual(self.event().reason, "sequence_exhausted")
            self.assertNotEqual(self.synchronize(state=State.UNLOCKED), previous)
            next_future, next_rid = self.command("LOCKED")
            self.assertTrue(next_rid.endswith(":00000001"))
            self.port.feed(f"OK {next_rid} LOCKED CHANGED\n")
            self.assertEqual(next_future.result(timeout=_WAIT).status, "success")

    def test_close_resolves_pending_command_and_closes_port(self):
        self.synchronize()
        future, _ = self.command("UNLOCKED")
        self.link.close()
        self.assertEqual(future.result(timeout=_WAIT).error, "link_closed")
        self.assertTrue(self.port.closed.is_set())
        self.assertIsNone(self.link.state)

    def test_close_waits_for_worker_completion_callback(self):
        self.synchronize()
        future, rid = self.command("UNLOCKED")
        entered = threading.Event()
        release = threading.Event()
        closed = threading.Event()
        callback_threads = []

        def on_completion(_):
            callback_threads.append(threading.current_thread())
            entered.set()
            release.wait(_WAIT)

        def close():
            self.link.close()
            closed.set()

        future.add_done_callback(on_completion)
        self.port.feed(f"OK {rid} UNLOCKED CHANGED\n")
        closer = threading.Thread(target=close, daemon=True)
        try:
            self.assertTrue(entered.wait(_WAIT))
            self.assertNotEqual(callback_threads, [threading.current_thread()])
            closer.start()
            self.assertFalse(closed.wait(0.05))
            self.assertFalse(self.port.closed.is_set())
        finally:
            release.set()
        self.assertTrue(closed.wait(_WAIT))
        self.assertTrue(self.port.closed.is_set())

    def test_cancelling_asyncio_wrapper_does_not_cancel_admitted_command(self):
        self.synchronize()

        async def cancel_wait():
            future = self.link.submit("UNLOCKED")
            wrapper = asyncio.wrap_future(future)
            wrapper.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await wrapper
            await asyncio.sleep(0)
            self.assertFalse(future.cancelled())
            return future

        future = asyncio.run(cancel_wait())
        cmd, rid, requested = self.port.writes.get(timeout=_WAIT).decode("ascii").split()
        self.assertEqual((cmd, requested), ("SET", "UNLOCKED"))
        self.port.feed(f"OK {rid} UNLOCKED CHANGED\n")
        self.assertEqual(future.result(timeout=_WAIT).status, "success")


class ProductionPortTest(unittest.TestCase):
    def test_default_factory_uses_contract_settings(self):
        port = MockPort()
        serial = Mock(return_value=port)
        link = SerialLink("test-device")
        self.addCleanup(link.close)
        with patch.dict(sys.modules, {"serial": SimpleNamespace(Serial=serial)}):
            link.start()
        port.writes.get(timeout=_WAIT)
        serial.assert_called_once_with(
            "test-device", baudrate=9600, bytesize=8, parity="N", stopbits=1,
            xonxoff=False, rtscts=False, dsrdtr=False, timeout=0.05, write_timeout=2.0,
        )


if __name__ == "__main__":
    unittest.main()
