"""Drive synthetic Pi devices from the headless browser test over stdin."""

import sqlite3
import sys
from pathlib import Path
from queue import Empty, Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep

from pi.camera import CameraStream
from pi.camera.test_camera import BLUE, RED, SyntheticCamera
from pi.serial_link import SerialLink
from pi.serial_link.test_link import MockPort

from .server import DoorlockServer


def main():
    ports = Queue()
    port = MockPort()
    ports.put(port)
    device = SyntheticCamera()
    camera = CameraStream(device, retry_delay=0.1)
    stop_video = Event()
    pause_video = Event()

    def open_port():
        try:
            return ports.get_nowait()
        except Empty:
            raise OSError("mock USB unavailable") from None

    def frames():
        publish = device.attempts.get(timeout=3)
        jpeg = RED
        while not stop_video.is_set():
            if pause_video.is_set():
                publish(None)
                while pause_video.is_set() and not stop_video.wait(0.1):
                    pass
                if stop_video.is_set():
                    return
                publish = device.attempts.get(timeout=3)
            publish(jpeg)
            jpeg = BLUE if jpeg is RED else RED
            stop_video.wait(0.2)

    def sync(serial_port):
        frame = serial_port.writes.get(timeout=5).decode()
        assert frame.startswith("!\nGET "), frame
        serial_port.feed(f"STATE {frame.split()[2]} LOCKED\n")

    def wait_for_video(test):
        deadline = monotonic() + 1
        while monotonic() < deadline:
            if test(server.camera_status()):
                return
            sleep(0.01)
        raise RuntimeError("Timed out waiting for camera transition")

    with TemporaryDirectory() as directory:
        database = Path(directory) / "state.sqlite3"
        serial = SerialLink(serial_factory=open_port, reply_timeout=2, retry_interval=0.1)
        with DoorlockServer(serial, camera, database, "", port=0, heartbeat=1) as server:
            server.origin = f"http://127.0.0.1:{server.server_port}"
            worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            worker.start()
            video = Thread(target=frames)
            video.start()
            locker = sqlite3.connect(database)
            try:
                sync(port)
                print(server.origin, flush=True)
                for raw in sys.stdin:
                    action = raw.strip()
                    if action == "take":
                        frame = port.writes.get(timeout=5).decode().strip()
                        assert frame.startswith("SET "), frame
                        print(frame, flush=True)
                        continue
                    if action.startswith("reply "):
                        _, rid, state = action.split()
                        port.feed(f"OK {rid} {state} CHANGED\n")
                    elif action == "keypad":
                        port.feed("EVENT KEYPAD UNLOCKED\n")
                    elif action == "pause-video":
                        pause_video.set()
                    elif action == "resume-video":
                        pause_video.clear()
                    elif action == "brief-video-loss":
                        revision = server.camera_status()["stream_revision"]
                        pause_video.set()
                        wait_for_video(lambda status: status["stream_revision"] > revision)
                        pause_video.clear()
                        wait_for_video(lambda status: status["status"] == "ready")
                    elif action == "lock-storage":
                        locker.execute("BEGIN IMMEDIATE")
                    elif action == "unlock-storage":
                        locker.rollback()
                    elif action == "timeout-sync":
                        sync(port)
                    elif action == "disconnect":
                        port.disconnect()
                    elif action == "reconnect":
                        port = MockPort()
                        ports.put(port)
                        sync(port)
                    else:
                        raise ValueError(f"Unknown test fixture action: {action}")
                    print("ok", flush=True)
            finally:
                locker.close()
                stop_video.set()
                video.join()
                server.shutdown()
                worker.join()


if __name__ == "__main__":
    main()
