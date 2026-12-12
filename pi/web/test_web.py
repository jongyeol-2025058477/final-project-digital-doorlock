"""Exercise the web service with the real adapters and simulated devices."""

import http.client
import json
import sqlite3
import unittest
from datetime import datetime, timezone
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

from pi.camera import CameraStream
from pi.camera.test_camera import BLUE, RED, SyntheticCamera
from pi.serial_link import LinkEvent, SerialLink, State
from pi.serial_link.test_link import MockPort

from .__main__ import https_origin
from .server import DoorlockServer
from .store import Store


class WebTest(unittest.TestCase):
    def setUp(self):
        directory = self.enter_directory()
        self.database = Path(directory) / "web.sqlite3"
        self.port = MockPort()
        self.ports = Queue()
        self.ports.put(self.port)
        link = SerialLink(serial_factory=self.open_port, reply_timeout=0.4, retry_interval=0.04)
        device = SyntheticCamera()
        camera = CameraStream(device, retry_delay=0.04)
        self.origin = "https://door.tailnet.ts.net"
        self.server = DoorlockServer(link, camera, self.database, self.origin, port=0, heartbeat=0.15)
        self.server.__enter__()
        self.worker = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.publish = device.attempts.get(timeout=2)
        self.sync(self.port)

    def stop_server(self):
        if self.worker is not None:
            self.server.shutdown()
            self.worker.join()
            self.server.__exit__()
            self.worker = None

    def enter_directory(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return directory.name

    def open_port(self):
        try:
            return self.ports.get_nowait()
        except Empty:
            raise OSError("USB disconnected") from None

    def open_http(self, path, *, method="GET", headers=None, body=None):
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        connection.request(method, path, body=body, headers=headers or {})
        response = connection.getresponse()
        self.addCleanup(connection.close)
        self.addCleanup(response.close)
        return response

    def api(self, path, **kwargs):
        response = self.open_http(path, **kwargs)
        return response.status, json.load(response)

    def post(self, command, *, origin=None, content_type="application/json"):
        return self.api("/api/commands", method="POST", body=json.dumps(command), headers={
            "Origin": origin or self.origin,
            "Content-Type": content_type,
        })

    def wait_for(self, read, predicate):
        deadline = monotonic() + 3
        value = read()
        while not predicate(value) and monotonic() < deadline:
            sleep(0.01)
            value = read()
        self.assertTrue(predicate(value), value)
        return value

    def snapshot(self):
        return self.api("/api/snapshot")[1]

    def sync(self, port):
        rid = port.writes.get(timeout=2).decode().split()[2]
        port.feed(f"STATE {rid} LOCKED\n")
        self.wait_for(self.snapshot, lambda data: data["serial_status"] == "ready")

    def sse(self, response):
        message = {}
        for _ in range(4):
            line = response.readline().decode().strip()
            if not line:
                return message
            key, value = line.split(": ", 1)
            message[key] = json.loads(value) if key == "data" else value
        self.fail("SSE event missing terminating line")

    def next_state(self, response):
        for _ in range(20):
            message = self.sse(response)
            if message.get("event") == "state":
                self.assertEqual(int(message["id"]), message["data"]["seq"])
                return message["data"]
        self.fail("no state event")

    def jpeg(self, response):
        self.assertEqual(response.readline(), b"--FRAME\r\n")
        self.assertEqual(response.readline(), b"Content-Type: image/jpeg\r\n")
        length = int(response.readline().split(b": ")[1])
        self.assertEqual(response.readline(), b"\r\n")
        result = response.read(length)
        self.assertEqual(response.read(2), b"\r\n")
        return result

    def command(self, target):
        return {"web_id": str(uuid4()), "target": target}

    def read_command(self, command):
        return self.api(f"/api/commands/{command['web_id']}")[1]

    def start_command(self, command):
        self.assertEqual(self.post(command)[0], 202)
        tx = self.port.writes.get(timeout=2).decode().rstrip("\n")
        operation, rid, target = tx.split()
        self.assertEqual((operation, target), ("SET", command["target"]))
        with sqlite3.connect(self.database) as db:
            self.assertEqual(db.execute(
                "SELECT rid, tx_frame FROM commands WHERE web_id = ?", (command["web_id"],),
            ).fetchone(), (rid, tx))
        return rid, tx

    def complete(self, command, outcome):
        return self.wait_for(lambda: self.read_command(command), lambda data: data["status"] == outcome)

    def test_video_commands_live_alerts_and_reopened_history(self):
        self.assertEqual(self.open_http("/camera.mjpg").status, 503)
        self.publish(RED)
        self.assertEqual(self.api("/api/camera")[1]["status"], "ready")
        video = self.open_http("/camera.mjpg")
        self.assertEqual(video.getheader("Content-Type"), "multipart/x-mixed-replace; boundary=FRAME")
        self.assertEqual(self.jpeg(video), RED)
        initial = self.snapshot()
        stream = self.open_http(f"/api/events?after={initial['cursor']}")
        ready = self.sse(stream)
        self.assertEqual(ready["event"], "ready")
        self.assertNotIn("id", ready)
        self.assertEqual(self.sse(stream)["event"], "heartbeat")

        changes = []
        for target, label in [("UNLOCKED", "문 열림"), ("LOCKED", "문 닫힘")]:
            command = self.command(target)
            rid, tx = self.start_command(command)
            reply = f"OK {rid} {target} CHANGED"
            self.assertEqual(self.read_command(command)["status"], "pending")
            self.port.feed(f"{reply}\n")
            result = self.complete(command, "success")
            event = self.next_state(stream)
            changes.append(event)
            self.assertEqual((event["source"], event["label"], event["web_id"]), (
                "REMOTE", label, command["web_id"],
            ))
            self.assertEqual(event["current_state"], result["state"])
            with sqlite3.connect(self.database) as db:
                sent, received, stamp = db.execute(
                    "SELECT sent_frame, rx_frame, received_at FROM commands WHERE rid = ?", (rid,),
                ).fetchone()
            self.assertEqual((sent, received, stamp), (tx, reply, event["received_at"]))
            self.assertEqual(datetime.fromisoformat(stamp).tzinfo, timezone.utc)

        self.publish(BLUE)
        self.assertEqual(self.jpeg(video), BLUE)
        self.port.feed("EVENT KEYPAD UNLOCKED\n")
        keypad = self.next_state(stream)
        self.assertEqual((keypad["source"], keypad["label"], keypad["web_id"], keypad["rid"]),
                         ("KEYPAD", "문 열림", None, None))
        changes.append(keypad)
        stream.close()
        self.assertEqual(self.snapshot()["history"], changes)
        replay = self.open_http("/api/events?after=0", headers={"Last-Event-ID": str(changes[0]["seq"])})
        self.assertEqual([self.next_state(replay), self.next_state(replay)], changes[1:])
        self.assertEqual(self.sse(replay)["event"], "ready")
        page = self.api(f"/api/history?before={keypad['seq']}&limit=1")[1]
        self.assertEqual(page, {"history": [changes[1]], "has_more": True})
        self.assertEqual(self.open_http("/").status, 200)
        self.assertEqual(self.open_http("/app.js").status, 200)
        self.assertEqual(self.open_http("/style.css").status, 200)

    def test_origin_json_idempotency_parallel_request_and_unchanged(self):
        command = self.command("LOCKED")
        self.assertEqual(self.post(command, origin="https://other.ts.net")[0], 403)
        self.assertEqual(self.post(command, content_type="text/plain")[0], 415)
        for invalid in [{}, {**command, "target": "OPEN"}, {**command, "web_id": "invalid"}]:
            self.assertEqual(self.post(invalid)[0], 400)
        self.assertEqual(self.api("/api/history?limit=51")[0], 400)
        self.assertEqual(self.api("/api/events?after=-1")[0], 400)
        self.assertEqual(self.api(f"/api/commands/{uuid4()}")[0], 404)
        self.assertEqual(https_origin(self.origin), self.origin)

        rid, _ = self.start_command(command)
        self.assertTrue(self.snapshot()["busy"])
        self.assertEqual(self.post(command)[0], 202)
        self.assertEqual(self.post({**command, "target": "UNLOCKED"})[0], 409)
        other = self.command("UNLOCKED")
        self.assertEqual(self.post(other)[1]["status"], "busy")
        self.port.feed(f"OK {rid} LOCKED UNCHANGED\n")
        self.assertEqual(self.complete(command, "success")["effect"], "UNCHANGED")
        self.assertEqual(self.post(command)[0], 200)
        self.assertEqual(self.post(other)[1]["status"], "busy")
        self.assertTrue(self.port.writes.empty())
        self.assertEqual(self.snapshot()["history"], [])

    def test_missing_reply_disconnect_and_resync(self):
        stream = self.open_http(f"/api/events?after={self.snapshot()['cursor']}")
        self.assertEqual(self.sse(stream)["event"], "ready")
        command = self.command("UNLOCKED")
        self.start_command(command)
        self.assertEqual(self.complete(command, "unknown")["error"], "reply_timeout")
        timeout = self.next_state(stream)
        self.assertEqual((timeout["serial_status"], timeout["current_state"]), ("unavailable", None))
        self.sync(self.port)
        self.assertEqual(self.next_state(stream)["kind"], "STATE")

        interrupted = self.command("UNLOCKED")
        self.start_command(interrupted)
        self.port.disconnect()
        self.assertEqual(self.complete(interrupted, "unknown")["error"], "serial_io_error")
        self.assertEqual(self.next_state(stream)["kind"], "UNKNOWN")
        disconnected = self.command("LOCKED")
        self.assertEqual(self.post(disconnected)[0], 202)
        self.complete(disconnected, "unknown")

        replacement = MockPort()
        self.ports.put(replacement)
        self.sync(replacement)
        self.assertEqual(self.next_state(stream)["current_state"], "LOCKED")
        self.assertEqual(self.read_command(command)["status"], "unknown")
        with sqlite3.connect(self.database) as db:
            rows = db.execute("SELECT rx_frame, received_at FROM commands").fetchall()
        self.assertEqual(rows, [(None, None)] * 3)

    def test_rejection_and_keypad_during_serial_sync(self):
        stream = self.open_http(f"/api/events?after={self.snapshot()['cursor']}")
        self.assertEqual(self.sse(stream)["event"], "ready")
        command = self.command("UNLOCKED")
        rid, _ = self.start_command(command)
        self.port.feed(f"ERR {rid} UNSYNC\nEVENT KEYPAD UNLOCKED\n")
        result = self.complete(command, "rejected")
        self.assertEqual(result["error"], "UNSYNC")
        rejected = self.next_state(stream)
        self.assertEqual((rejected["reason"], rejected["web_id"]), ("UNSYNC", command["web_id"]))
        keypad = self.next_state(stream)
        self.assertEqual((keypad["state"], keypad["current_state"], keypad["label"]),
                         ("UNLOCKED", None, "문 열림"))

    def test_database_lock_disables_control_and_retries_fifo_and_result(self):
        stream = self.open_http(f"/api/events?after={self.snapshot()['cursor']}")
        self.assertEqual(self.sse(stream)["event"], "ready")
        command = self.command("LOCKED")
        rid, _ = self.start_command(command)
        reply = f"OK {rid} LOCKED CHANGED"
        lock = sqlite3.connect(self.database)
        self.addCleanup(lock.close)
        keypad = "EVENT KEYPAD UNLOCKED\n"
        with self.assertLogs("pi.web.server", level="ERROR"), lock:
            lock.execute("BEGIN EXCLUSIVE")
            self.port.feed(f"{keypad}{reply}\n{keypad * 103}")
            self.assertTrue(self.port.wait_until_drained())
            for _ in range(10):
                unavailable = self.sse(stream)
                if unavailable["event"] == "storage":
                    self.assertEqual(unavailable["data"]["storage_status"], "unavailable")
                    break
            else:
                self.fail("no storage failure event")
            snapshot = self.snapshot()
            self.assertEqual(snapshot["serial_status"], "unavailable")
            self.assertIsNone(snapshot["state"])
            self.assertEqual(snapshot["history"], [])
            self.assertEqual(self.post(self.command("UNLOCKED")), (503, {"error": "storage_unavailable"}))
            self.assertEqual(self.post(command)[0], 202)
            self.assertEqual(self.read_command(command)["status"], "pending")
            self.assertTrue(self.port.writes.empty())

        changes = []
        for _ in range(125):
            message = self.sse(stream)
            if message["event"] == "state":
                changes.append(message["data"])
            if message["event"] == "storage":
                self.assertEqual(message["data"]["storage_status"], "ready")
                self.assertEqual(message["data"]["state"], "UNLOCKED")
                break
        else:
            self.fail("no storage recovery event")
        self.assertEqual([event["source"] for event in changes], ["KEYPAD", "REMOTE"] + ["KEYPAD"] * 103)
        self.assertEqual([event["state"] for event in changes], ["UNLOCKED", "LOCKED"] + ["UNLOCKED"] * 103)
        self.assertEqual(self.snapshot()["history"], changes[-50:])
        self.assertEqual(self.read_command(command)["state"], "LOCKED")
        self.assertEqual(self.post(command)[1]["status"], "success")
        self.assertTrue(self.port.writes.empty())

    def test_shutdown_finishes_with_database_still_locked(self):
        lock = sqlite3.connect(self.database)
        self.addCleanup(lock.close)
        with self.assertLogs("pi.web.server", level="ERROR") as logged, lock:
            lock.execute("BEGIN IMMEDIATE")
            self.port.feed("EVENT KEYPAD UNLOCKED\n")
            self.wait_for(self.snapshot, lambda data: data["storage_status"] == "unavailable")
            stopping = Thread(target=self.stop_server)
            stopping.start()
            stopping.join(timeout=2)
            self.assertFalse(stopping.is_alive())
        self.assertTrue(any("queued writes could not finish" in line for line in logged.output))


class StorageTest(unittest.TestCase):
    def test_reopening_recovers_pending_and_orders_identical_receive_times(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "web.sqlite3"
            web_id = str(uuid4())
            stamp = datetime(2026, 12, 5, tzinfo=timezone.utc)
            store = Store(path)
            try:
                store.reserve(web_id, State.LOCKED)
                store.record(LinkEvent("STATE", State.LOCKED, stamp))
                for _ in range(51):
                    store.record(LinkEvent("KEYPAD", State.UNLOCKED, stamp))
                cursor = store.snapshot()["cursor"]
            finally:
                store.close()

            store = Store(path)
            try:
                store.recover()
                self.assertEqual(store.command(web_id)["error"], "web_restart")
                snapshot = store.snapshot()
                self.assertEqual(snapshot["cursor"], cursor + 1)
                self.assertEqual(snapshot["serial_status"], "unavailable")
                self.assertIsNone(snapshot["state"])
                self.assertFalse(snapshot["busy"])
                self.assertEqual([row["seq"] for row in snapshot["history"]], list(range(3, 53)))
                self.assertEqual({row["received_at"] for row in snapshot["history"]}, {stamp.isoformat()})
                earlier = store.history(3, 50)
                self.assertEqual([row["seq"] for row in earlier["history"]], [2])
                self.assertFalse(earlier["has_more"])
            finally:
                store.close()
