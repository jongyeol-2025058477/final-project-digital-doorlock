"""Substitute native camera calls inside a real capture subprocess."""

import json
import os
import runpy
import sys
from pathlib import Path
from threading import Event, Thread
from types import ModuleType

HERE = Path(__file__).parent
MODE = os.environ["CAMERA_TEST_MODE"]
PROBE = Path(os.environ["CAMERA_TEST_PROBE"])
FIRST_ATTEMPT = not PROBE.exists()
JPEG = (HERE / "blue.jpg").read_bytes()
RED = (HERE / "red.jpg").read_bytes()


def note(event):
    with PROBE.open("a") as log:
        print(event, file=log)


class FakePicamera2:
    @staticmethod
    def global_camera_info():
        return [{"Id": "probe", "Model": "probe-sensor", "Num": 0}]

    def __init__(self, camera_num):
        self.stopping = Event()
        self.worker = None

    def create_video_configuration(self, **settings):
        return settings

    def configure(self, settings):
        self.settings = settings

    def camera_configuration(self):
        return self.settings

    def start_encoder(self, encoder, output):
        self.output = output

    def start(self):
        note("start")
        if FIRST_ATTEMPT and MODE == "startup":
            Event().wait()

        def capture():
            frame = JPEG
            while not self.stopping.wait(0.1):
                self.output.write(frame)
                frame = RED if frame is JPEG else JPEG
                if FIRST_ATTEMPT and MODE == "cleanup":
                    return

        self.worker = Thread(target=capture, daemon=True)
        self.worker.start()

    def stop(self):
        note("cleanup")
        if FIRST_ATTEMPT and MODE == "cleanup":
            Event().wait()
        self.stopping.set()
        if self.worker is not None:
            self.worker.join()

    def stop_encoder(self):
        pass

    def close(self):
        note("closed")


if FIRST_ATTEMPT and MODE == "partial":
    # Announce a complete frame and then stall with an incomplete one.
    pipe = sys.stdout.buffer
    pipe.write(json.dumps("probe-sensor").encode() + b"\n")
    pipe.write(len(JPEG).to_bytes(4, "big") + JPEG)
    pipe.write(len(JPEG).to_bytes(4, "big") + JPEG[:10])
    pipe.flush()
    note("partial")
    Event().wait()

root = ModuleType("picamera2")
encoders = ModuleType("picamera2.encoders")
outputs = ModuleType("picamera2.outputs")
root.Picamera2 = FakePicamera2
encoders.JpegEncoder = object
outputs.FileOutput = lambda output: output
sys.modules.update({
    "picamera2": root, "picamera2.encoders": encoders, "picamera2.outputs": outputs,
})
runpy.run_path(str(HERE.parent / "_capture.py"), run_name="__main__")
