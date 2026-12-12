"""Exercise the camera contract with no Pi libraries or hardware."""

import http.client
import json
import logging
import os
import subprocess
import unittest
from contextlib import ExitStack, contextmanager
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, sleep
from types import ModuleType
from unittest.mock import Mock, patch

from pi.camera import CameraStream, Picamera2Backend
from pi.camera._capture import _Picamera2Device

_FIXTURES = Path(__file__).with_name("fixtures")
RED = (_FIXTURES / "red.jpg").read_bytes()
BLUE = (_FIXTURES / "blue.jpg").read_bytes()


class SyntheticCamera:
    def __init__(self, missing=False):
        self.missing = missing
        self.attempts = Queue()
        self.closed = Queue()
        self.settings = None

    def start(self, publish, **settings):
        self.settings = settings
        self.attempts.put(publish)
        if self.missing:
            raise RuntimeError("No synthetic camera")
        return "synthetic"

    def close(self):
        self.closed.put(None)


class CameraHandler(BaseHTTPRequestHandler):
    camera = None

    def do_GET(self):
        if self.path == "/api/camera":
            body = json.dumps(self.camera.status()).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != "/camera.mjpg":
            self.send_error(404)
            return
        response = self.camera.open_mjpeg()
        try:
            self.send_response(response.status_code)
            for name, value in response.headers.items():
                self.send_header(name, value)
            self.end_headers()
            for part in response.body:
                self.wfile.write(part)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            response.body.close()

    def log_message(self, *_args):
        pass


class CameraTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(logging.getLogger("pi.camera"), "disabled", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def start_camera(self, *, missing=False, **kwargs):
        backend = SyntheticCamera(missing)
        camera = CameraStream(backend, **kwargs)
        self.addCleanup(camera.close)
        camera.start()
        return camera, backend

    def assert_status(self, camera, expected):
        deadline = monotonic() + 2
        while camera.status()["status"] != expected and monotonic() < deadline:
            sleep(0.005)
        self.assertEqual(camera.status()["status"], expected)

    def serve(self, camera):
        class Handler(CameraHandler):
            pass

        Handler.camera = camera
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        self.addCleanup(server.server_close)
        self.addCleanup(worker.join)
        self.addCleanup(server.shutdown)
        return server.server_port

    def get(self, port, path):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        self.addCleanup(connection.close)
        connection.request("GET", path)
        response = connection.getresponse()
        self.addCleanup(response.close)
        return response

    def read_part(self, response, jpeg):
        self.assertEqual(response.readline(), b"--FRAME\r\n")
        self.assertEqual(response.readline(), b"Content-Type: image/jpeg\r\n")
        self.assertEqual(
            response.readline(), f"Content-Length: {len(jpeg)}\r\n".encode()
        )
        self.assertEqual(response.readline(), b"\r\n")
        self.assertEqual(response.read(len(jpeg)), jpeg)
        self.assertEqual(response.read(2), b"\r\n")

    def test_one_http_response_delivers_distinct_jpegs_and_accepts_reconnect(self):
        camera, backend = self.start_camera()
        publish = backend.attempts.get(timeout=2)
        self.assert_status(camera, "starting")
        self.assertEqual(camera.open_mjpeg().status_code, 503)
        publish(RED)
        self.assert_status(camera, "ready")
        port = self.serve(camera)
        response = self.get(port, "/camera.mjpg")
        self.assertEqual(response.status, 200)
        self.assertEqual(
            response.getheader("Content-Type"), "multipart/x-mixed-replace; boundary=FRAME"
        )
        self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
        self.read_part(response, RED)
        publish(BLUE)
        self.read_part(response, BLUE)
        publish(RED)
        self.read_part(response, RED)
        response.close()
        self.read_part(self.get(port, "/camera.mjpg"), RED)
        self.assertTrue(backend.attempts.empty())

    def test_missing_camera_status_and_recovery(self):
        camera, backend = self.start_camera(missing=True, retry_delay=0.5)
        backend.closed.get(timeout=2)
        port = self.serve(camera)
        response = self.get(port, "/api/camera")
        self.assertEqual(response.status, 200)
        self.assertEqual(json.load(response), {
            "status": "unavailable", "sensor": None, "width": 640, "height": 480,
            "target_fps": 10, "last_frame_at": None,
        })
        stream = self.get(port, "/camera.mjpg")
        self.assertEqual(stream.status, 503)
        self.assertEqual(stream.read(), b"")
        backend.missing = False
        backend.attempts.get(timeout=2)
        backend.attempts.get(timeout=2)(BLUE)
        self.assert_status(camera, "ready")
        status = json.load(self.get(port, "/api/camera"))
        self.assertEqual(status["sensor"], "synthetic")
        self.assertEqual(datetime.fromisoformat(status["last_frame_at"]).utcoffset(), timedelta(0))
        self.assertEqual(backend.settings, {"width": 640, "height": 480, "target_fps": 10})
        self.read_part(self.get(port, "/camera.mjpg"), BLUE)

    def test_stall_ends_stream_and_old_callback_cannot_publish_into_recovery(self):
        camera, backend = self.start_camera(frame_timeout=0.25, retry_delay=0.2)
        old_publish = backend.attempts.get(timeout=2)
        old_publish(RED)
        self.assert_status(camera, "ready")
        response = self.get(self.serve(camera), "/camera.mjpg")
        self.read_part(response, RED)
        self.assertEqual(response.read(), b"--FRAME--\r\n")
        self.assert_status(camera, "unavailable")
        self.assertIsNotNone(camera.status()["last_frame_at"])
        backend.closed.get(timeout=2)
        publish = backend.attempts.get(timeout=2)
        old_publish(RED)
        self.assert_status(camera, "starting")
        publish(BLUE)
        self.assert_status(camera, "ready")
        self.assertIn(BLUE, next(camera.open_mjpeg().body))

    def test_stall_before_first_frame_retries(self):
        camera, backend = self.start_camera(frame_timeout=0.1, retry_delay=0)
        backend.attempts.get(timeout=2)
        backend.closed.get(timeout=2)
        backend.attempts.get(timeout=2)(RED)
        self.assert_status(camera, "ready")

    def test_slow_subscriber_skips_frames_and_can_close_independently(self):
        camera, backend = self.start_camera()
        publish = backend.attempts.get(timeout=2)
        publish(RED)
        self.assert_status(camera, "ready")
        slow = camera.open_mjpeg().body
        fast = camera.open_mjpeg().body
        self.assertEqual(next(slow), next(fast))
        publish(BLUE)
        self.assertIn(BLUE, next(fast))
        publish(RED)
        self.assertIn(RED, next(fast))
        self.assertIn(RED, next(slow))
        stopped = Queue()
        worker = Thread(target=lambda: stopped.put(next(slow, None)), daemon=True)
        worker.start()
        slow.close()
        self.assertIsNone(stopped.get(timeout=2))
        worker.join()
        publish(BLUE)
        self.assertIn(BLUE, next(fast))

    def test_close_ends_clients_and_service_can_restart(self):
        camera, backend = self.start_camera()
        backend.attempts.get(timeout=2)(RED)
        self.assert_status(camera, "ready")
        stream = camera.open_mjpeg().body
        camera.start()
        camera.close()
        backend.closed.get_nowait()
        self.assertEqual(next(stream), b"--FRAME--\r\n")
        self.assertIsNone(next(stream, None))
        self.assertEqual(camera.status()["status"], "unavailable")
        camera.start()
        backend.attempts.get(timeout=2)(BLUE)
        self.assert_status(camera, "ready")
        self.assertIn(BLUE, next(camera.open_mjpeg().body))


class CameraProcessTests(unittest.TestCase):
    @contextmanager
    def probe(self, mode, *, frame_timeout=0.75):
        with TemporaryDirectory() as directory, ExitStack() as context:
            notes = Path(directory) / "capture.log"
            context.enter_context(patch.dict(os.environ, {
                "CAMERA_TEST_MODE": mode,
                "CAMERA_TEST_PROBE": str(notes),
            }))
            context.enter_context(patch(
                "pi.camera.picamera._CAPTURE_SCRIPT", _FIXTURES / "capture_probe.py"
            ))
            context.enter_context(patch("pi.camera.picamera._EXIT_TIMEOUT", 0.15))
            for logger in ("pi.camera", "pi.camera.picamera"):
                context.enter_context(patch.object(logging.getLogger(logger), "disabled", True))
            events = Queue()
            children = []
            popen = subprocess.Popen

            def record_process(*args, **kwargs):
                previous_exited = all(child.poll() is not None for child in children)
                child = popen(*args, **kwargs)
                children.append(child)
                events.put((child, previous_exited))
                return child

            context.enter_context(patch(
                "pi.camera.picamera.subprocess.Popen", side_effect=record_process
            ))
            camera = CameraStream(frame_timeout=frame_timeout, retry_delay=0.25)
            camera.start()
            try:
                yield camera, notes, events
            finally:
                camera.close()

    def wait_until(self, predicate):
        deadline = monotonic() + 5
        while not predicate():
            if monotonic() >= deadline:
                self.fail("Expected camera subprocess event did not occur")
            sleep(0.01)

    def test_reaps_hung_process_before_retrying(self):
        for mode in ("startup", "partial", "cleanup"):
            with self.subTest(mode=mode), self.probe(mode) as (camera, notes, events):
                first, _ = events.get(timeout=5)
                if mode != "startup":
                    self.wait_until(lambda: camera.status()["status"] == "ready")
                    body = camera.open_mjpeg().body
                    self.assertIn(BLUE, next(body))
                    self.assertEqual(next(body), b"--FRAME--\r\n")
                self.wait_until(lambda: camera.status()["status"] == "unavailable")
                self.assertEqual(camera.open_mjpeg().status_code, 503)
                second, previous_exited = events.get(timeout=5)
                self.assertTrue(previous_exited)
                self.assertIsNotNone(first.poll())
                self.wait_until(lambda: camera.status()["status"] == "ready")
                self.assertEqual(camera.status()["sensor"], "probe-sensor")
                self.assertIn(b"Content-Type: image/jpeg", next(camera.open_mjpeg().body))
                if mode in ("partial", "cleanup"):
                    self.assertIn(mode, notes.read_text())
                camera.close()
                self.assertEqual(second.poll(), 0)
                self.assertTrue(notes.read_text().endswith("closed\n"))

    def test_relays_distinct_jpegs_from_capture_process(self):
        with self.probe("continuous") as (camera, _notes, _events):
            self.wait_until(lambda: camera.status()["status"] == "ready")
            body = camera.open_mjpeg().body
            parts = [next(body) for _ in range(3)]
            self.assertTrue(any(RED in part for part in parts))
            self.assertTrue(any(BLUE in part for part in parts))

    def test_service_close_reaps_child_blocked_in_start(self):
        with self.probe("startup", frame_timeout=10) as (camera, notes, events):
            child, _ = events.get(timeout=5)
            self.wait_until(lambda: notes.exists() and "start" in notes.read_text())
            done = Queue()

            def close():
                camera.close()
                done.put(None)

            Thread(target=close, daemon=True).start()
            done.get(timeout=2)
            self.assertIsNotNone(child.poll())
            self.assertEqual(camera.status()["status"], "unavailable")
            self.assertTrue(events.empty())

    def test_unreaped_process_prevents_reopening_camera(self):
        process = Mock()
        process.poll.return_value = None
        process.wait.side_effect = subprocess.TimeoutExpired("capture", 0.15)
        with (
            patch("pi.camera.picamera.subprocess.Popen", return_value=process) as popen,
            patch("pi.camera.picamera.Thread"),
            self.assertLogs("pi.camera.picamera", level="WARNING"),
        ):
            backend = Picamera2Backend()
            settings = {"width": 640, "height": 480, "target_fps": 10}
            backend.start(Mock(), **settings)
            with self.assertRaises(subprocess.TimeoutExpired):
                backend.close()
            process.kill.assert_called_once()
            self.assertEqual(process.wait.call_count, 2)
            with self.assertRaisesRegex(RuntimeError, "has not been reaped"):
                backend.start(Mock(), **settings)
            popen.assert_called_once()


class Picamera2DeviceTests(unittest.TestCase):
    def setUp(self):
        root = ModuleType("picamera2")
        encoders = ModuleType("picamera2.encoders")
        outputs = ModuleType("picamera2.outputs")
        root.Picamera2 = self.picamera = Mock()
        encoders.JpegEncoder = self.encoder = Mock()
        outputs.FileOutput = self.file_output = Mock(side_effect=lambda output: output)
        patcher = patch.dict("sys.modules", {
            "picamera2": root, "picamera2.encoders": encoders, "picamera2.outputs": outputs
        })
        patcher.start()
        self.addCleanup(patcher.stop)
        self.picamera.global_camera_info.return_value = [
            {"Num": 1, "Id": "first", "Model": "A"},
            {"Num": 0, "Id": "second", "Model": "B"},
        ]
        self.device = self.picamera.return_value
        self.device.camera_configuration.return_value = {"main": {"size": (640, 480)}}

    def test_selects_camera_and_configures_jpeg_recording(self):
        backend = _Picamera2Device(camera_id="second")
        publish = Mock()
        self.assertEqual(backend.start(publish, width=640, height=480, target_fps=10), "B")
        self.picamera.assert_called_once_with(camera_num=1)
        self.device.create_video_configuration.assert_called_once_with(
            main={"size": (640, 480), "format": "RGB888"},
            controls={"FrameRate": 10}, display=None,
        )
        self.device.configure.assert_called_once_with(self.device.create_video_configuration.return_value)
        encoder, output = self.device.start_encoder.call_args.args
        self.assertIs(encoder, self.encoder.return_value)
        self.assertEqual(output.write(memoryview(RED)), len(RED))
        publish.assert_called_once_with(RED)
        self.device.start.assert_called_once()
        backend.close()
        backend.close()
        self.device.stop.assert_called_once()
        self.device.stop_encoder.assert_called_once()
        self.device.close.assert_called_once()

    def test_default_selects_first_camera_in_sorted_list(self):
        backend = _Picamera2Device()
        self.addCleanup(backend.close)
        self.assertEqual(backend.start(Mock(), width=640, height=480, target_fps=10), "A")
        self.picamera.assert_called_once_with(camera_num=0)

    def test_unrecognized_camera_does_not_open_hardware(self):
        with self.assertRaisesRegex(RuntimeError, "No matching Pi camera"):
            _Picamera2Device(camera_id="missing").start(
                Mock(), width=640, height=480, target_fps=10
            )
        self.picamera.assert_not_called()

    def test_closes_camera_even_when_capture_start_and_stop_raise(self):
        backend = _Picamera2Device()
        self.device.start.side_effect = RuntimeError("Start failed")
        self.device.stop.side_effect = RuntimeError("Stop failed")
        with self.assertRaisesRegex(RuntimeError, "Start failed"):
            backend.start(Mock(), width=640, height=480, target_fps=10)
        self.picamera.assert_called_once_with(camera_num=0)
        with self.assertRaisesRegex(RuntimeError, "Stop failed"):
            backend.close()
        self.device.stop_encoder.assert_called_once()
        self.device.close.assert_called_once()

    def test_rejects_adjusted_dimensions_before_starting_recording(self):
        backend = _Picamera2Device()
        self.device.camera_configuration.return_value = {"main": {"size": (608, 480)}}
        with self.assertRaisesRegex(RuntimeError, "adjusted"):
            backend.start(Mock(), width=640, height=480, target_fps=10)
        self.device.start_encoder.assert_not_called()
        backend.close()
        self.device.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
