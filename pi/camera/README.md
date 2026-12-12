# Pi 카메라와 MJPEG

라즈베리파이의 카메라에서 JPEG 프레임을 받아 [스마트폰 웹 화면](../web/README.md)에 실시간 영상으로 전송한다.

## 웹 서비스 연결

Pi의 단일 웹 서비스 프로세스에서 `CameraStream` 인스턴스를 하나 만들고 서비스 시작 때 `start()`, 종료 때 `close()`를 호출한다. Raspberry Pi에서 실행할 때는 서비스의 Python이 Picamera2를 가져올 수 있어야 한다. 기본 백엔드는 인식된 첫 카메라를 선택한다. 여러 카메라가 연결된 경우 `rpicam-hello --list-cameras`에서 확인한 장치 경로를 libcamera ID로 지정한다.

```python
from pi.camera import CameraStream, Picamera2Backend

camera = CameraStream()
# 입력을 지정할 때: camera = CameraStream(Picamera2Backend(camera_id=selected_id))
camera.start()
```

| 경로 | 연결할 Python API | HTTP 응답 |
| --- | --- | --- |
| `GET /api/camera` | `camera.status()` | 딕셔너리를 JSON으로 반환한다. `status`는 `starting`, `ready`, `unavailable` 중 하나다. `sensor`는 모델명 또는 null이다. `width`, `height`, `target_fps` 기본값은 640, 480, 10이다. `last_frame_at`은 Pi의 UTC ISO 8601 시각 또는 null이다. |
| `GET /camera.mjpg` | `camera.open_mjpeg()` | `status_code`와 `headers`를 적용하고 `body`를 프레임별로 전송한다. 첫 JPEG가 준비되면 200과 `multipart/x-mixed-replace; boundary=FRAME`, 준비 전이나 장애 중에는 빈 503 응답이다. |

`body`는 다음 JPEG를 기다리는 동기 이터레이터다. 웹 어댑터는 각 파트를 즉시 흘려보내고 쓰기 실패, 연결 취소 또는 정상 종료 시 `body.close()`를 호출한다. 비동기 웹 서버에서는 동기 이터레이션을 작업 스레드에서 실행한다. 클라이언트가 느리면 중간 프레임을 건너뛴다. 전체 MJPEG 응답의 길이는 정해져 있지 않으며, 각 JPEG 파트에 `Content-Length`가 있다.

카메라 초기화가 실패하거나 JPEG가 5초간 갱신되지 않으면 상태가 `unavailable`로 바뀐다. 기존 스트림은 닫히며 작업자가 5초 뒤 재초기화를 시도한다. 웹은 `/api/camera` 응답으로 장애를 표시하고, 준비되면 `<img>`의 영상 연결을 새로 연다. 스트림 종료 후 브라우저가 마지막 JPEG를 계속 표시할 수 있으므로 장애 판정에 이미지 오류 이벤트와 상태 조회를 함께 사용한다.

Picamera2 초기화, 인코딩, 정리는 전용 Python 자식 프로세스에서 실행한다. 웹 프로세스의 카메라 작업자는 JPEG 중간에 전송이 멈춰도 프레임 시한을 처리한다. 재시도 또는 서비스 종료 시 자식에 정상 정리를 요청하고 0.5초 후에도 살아 있으면 강제 종료한다. 강제 종료 후에도 0.5초 안에 회수되지 않으면 다음 시도에서 회수 여부를 다시 확인한다. 이전 프로세스가 종료된 뒤에 카메라를 다시 연다.

## 시험

저장소 루트에서 `python3 -B -m unittest -v pi.camera.test_camera`를 실행한다. 표준 라이브러리와 640×480 합성 JPEG 두 장으로 단일 로컬 HTTP 응답의 연속 파트, 상태 API, 카메라 복구, 종료와 재접속을 시험한다. Picamera2 모의 모듈로 복수 센서 선택을 확인하고, 자식 프로세스의 초기화·부분 JPEG 전송·정리를 각각 멈춰 종료와 재시도를 검증한다. 실물 시험에서는 카메라 상태와 스마트폰의 영상 갱신을 확인한다.
