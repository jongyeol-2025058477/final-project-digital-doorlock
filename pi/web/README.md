# Pi 도어락 웹 실행 및 시험

한 프로세스에서 카메라, Uno USB 시리얼, SQLite 기록을 관리한다. 모바일 브라우저는 영상과 상태·제어·기록을 같은 HTTPS 주소에서 연다. 앱은 Pi의 `127.0.0.1:8000`에서 수신하고, 스마트폰은 tailnet 내부의 Tailscale Serve를 거친다.

## Raspberry Pi OS에서 실행

1. 카메라와 Uno를 연결한 Pi에서 저장소 루트를 연다. 아래 명령으로 카메라 ID와 시리얼 포트, Pi 시계 동기화를 확인한다. Uno에 안정적인 `/dev/serial/by-id/…` 링크가 있으면 그 경로를 쓰고, 없으면 실제 포트를 확인한다. 실행 계정에 포트의 읽기·쓰기 권한을 부여한다. Raspberry Pi OS에서 포트 소유 그룹이 `dialout`이면 `sudo usermod -aG dialout "$(id -un)"` 실행 후 다시 로그인한다.

   ```sh
   rpicam-hello --list-cameras
   ls -l /dev/serial/by-id/ /dev/ttyACM* /dev/ttyUSB* 2>/dev/null
   timedatectl status
   ```

2. 시스템의 Picamera2와 libcamera 모듈을 읽을 수 있도록 가상 환경을 만든다. Uno 시리얼 의존성은 기존 요구사항 파일로 설치한다. [Raspberry Pi 카메라 소프트웨어](https://www.raspberrypi.com/documentation/accessories/camera-software.html) · [카메라 모듈 가이드](../camera/README.md) · [시리얼 가이드](../serial_link/README.md)

   ```sh
   sudo apt update
   sudo apt install python3-venv python3-picamera2
   python3 -m venv --system-site-packages .venv
   .venv/bin/python -m pip install -r pi/serial_link/requirements.txt
   .venv/bin/python -c 'import picamera2, serial'
   ```

3. 카메라 접근 및 시리얼 포트 권한이 있는 일반 계정으로 서비스를 실행한다. `door-pi.example.ts.net`은 아래 Serve 설정이 알려 준 실제 이름으로 바꾼다. `--origin`에는 끝 슬래시 없이 HTTPS 출처만 입력한다. 카메라가 여러 개면 `--camera-id`에 `rpicam-hello --list-cameras`의 장치 경로를 추가한다. DB 경로는 실행을 다시 해도 동일하게 유지한다.

   ```sh
   .venv/bin/python -m pi.web \
     --origin https://door-pi.example.ts.net \
     --serial-port /dev/ttyACM0 \
     --database "$HOME/.local/state/doorlock/web.sqlite3"
   ```

4. Pi에서 아래 두 응답을 확인한다. Uno 동기화가 완료되면 스냅샷의 `serial_status`가 `ready`로 바뀐다. 카메라 준비 후 `/api/camera`는 `status: ready`와 실제 센서 정보를 반환한다. Uno 프레임 진단이 필요하면 `--debug`를 추가한다. 종료하려면 Ctrl+C를 누른다.

   ```sh
   curl -fsS http://127.0.0.1:8000/api/snapshot
   curl -fsS http://127.0.0.1:8000/api/camera
   ```

## 승인된 스마트폰에서 접속

1. Pi와 시험 스마트폰을 같은 tailnet에 등록한다. 관리 콘솔에서 장치 승인을 활성화하고 Pi와 시험 스마트폰을 승인한다. Pi와 스마트폰의 Tailscale IPv4·IPv6를 확인하고, tailnet의 MagicDNS와 HTTPS 인증서를 활성화한다. [장치 승인](https://tailscale.com/docs/features/access-control/device-management/device-approval) · [HTTPS 설정](https://tailscale.com/docs/how-to/set-up-https-certificates)

2. 접근 정책의 `grants` 배열에 승인 스마트폰을 출발지로, Pi를 목적지로 하는 443 허용 규칙을 추가한다. 아래 예제의 주소 네 개를 실제 값으로 바꾼다. Pi의 `tcp:443`에 적용되는 다른 grant나 ACL도 검토한다. 기본 전체 허용 규칙이 Pi에 적용되면 그 범위를 좁혀 이 스마트폰만 접근하게 한다. [Grants 문법](https://tailscale.com/docs/reference/syntax/grants) · [정책 셀렉터](https://tailscale.com/docs/reference/targets-and-selectors)

   ```json
   {
     "src": ["100.64.0.10/32", "fd7a:115c:a1e0::10/128"],
     "dst": ["100.64.0.20/32", "fd7a:115c:a1e0::20/128"],
     "ip": ["tcp:443"]
   }
   ```

3. Pi에서 Serve를 설정하고 출력된 tailnet 전용 HTTPS URL을 확인한다. 그 주소를 Pi 서비스의 `--origin`에도 사용한다. [Tailscale Serve 명령](https://tailscale.com/docs/reference/tailscale-cli/serve)

   ```sh
   sudo tailscale serve --bg http://127.0.0.1:8000
   tailscale serve status
   ```

4. 승인 스마트폰에서 Wi-Fi를 끄고 모바일 데이터와 Tailscale을 켠다. 표시된 `https://<pi>.<tailnet>.ts.net/`를 열어 영상, Pi·시리얼 상태, 잠금·해제 버튼을 확인한다. 승인되지 않은 다른 장치에서도 같은 주소를 열어 접근이 거부되는지 확인한다. 공유를 중지하려면 Pi에서 `sudo tailscale serve --https=443 off`를 실행한다.

## 모의 장치 시험

저장소 루트에서 Python 3.9 이상으로 실행한다. SQLite 이력 복구, 수신 시각이 같을 때의 순번 정렬, Origin 및 UUID 검증, 중복·동시 조작, MJPEG와 HTTP 동시 사용, SSE 재개, 거부·무응답·USB 단절과 재동기화, SQLite 잠금 중 조작 차단·순서대로 복구·서비스 종료를 확인한다. Python 시험은 표준 라이브러리만 사용한다.

```sh
python3 -B -m unittest -v pi.web.test_web
```

브라우저 시험에는 Node.js, Playwright와 Playwright Chromium이 필요하다. 아래 명령은 저장소 루트에서 브라우저 테스트 의존성을 준비한다. 별도 환경에 이미 설치된 Playwright가 있으면 모듈 검색 경로(`NODE_PATH`)를 지정해 기존 설치를 사용할 수 있다. 필요하면 `DOORLOCK_PYTHON`으로 Python 실행 파일, `DOORLOCK_BROWSER`로 설치된 Chrome 채널(`chrome`)을 지정한다.

```sh
npm install --no-save --no-package-lock playwright
npx playwright install chromium
node pi/web/test_browser.cjs
```

390 × 844 화면에서 합성 프레임 연속 재생 중 잠금·해제, 키패드 알림, 새로고침 뒤 KST 기록, POST 응답 유실과 진행 중 요청 복원, 무응답과 단절 표시, SQLite 잠금 복구, 상태 조회 사이에 끊겼다 복구된 영상의 재접속을 확인한다.
