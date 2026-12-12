# 컴퓨터운영 기말 프로젝트 | 원격 디지털 도어락

스마트폰으로 현관 앞 영상을 보면서 잠금을 제어하고, 현장에서는 키패드로 잠금을 해제할 수 있는 실습 모형입니다. 라즈베리파이는 영상과 조작 기록을 관리하고, 아두이노는 비밀번호를 확인한 뒤 **빨간 LED로 잠금, 초록 LED로 해제**를 표시합니다.

## 시스템 구성도

```mermaid
flowchart TB
    camera["IMX219 카메라"] -->|영상| pi["라즈베리파이 5<br/>웹 서버 · 카메라"]
    phone["스마트폰 웹"] <-->|"Tailscale · HTTPS"| pi
    pi -->|"조작 시각과 결과"| history[("SQLite 이력")]
    pi <-->|"USB 시리얼 · 9600 bps"| board["아두이노<br/>비밀번호 판정 · 잠금 제어"]
    keypad["4×4 키패드"] -->|현장 입력| board
    board --> locked["잠금 · 빨간 LED"]
    board --> unlocked["해제 · 초록 LED"]
    style locked fill:#ffe5e5,stroke:#b03333,color:#781b1b
    style unlocked fill:#ddf6e6,stroke:#218452,color:#124d2d
```

스마트폰에서 ‘잠금 해제’를 누르면 라즈베리파이가 아두이노에 명령을 보냅니다. 아두이노가 LED를 전환하고 결과를 회신하면 웹 화면이 바뀝니다. 웹에서 보낸 명령과 키패드로 입력한 조작은 이력에서 구분할 수 있습니다.

## 실물 검증 결과

<p align="center">
  <img src="docs/prototype-locked.jpg" alt="키패드와 아두이노를 라즈베리파이에 연결하고 브레드보드의 빨간 잠금 LED를 켠 모습" width="380">
</p>
<p align="center"><em>잠금 상태에서 빨간 LED가 켜진 실습 모형</em></p>

| 검증 항목 | 관찰한 결과 |
|---|---|
| 실시간 영상 | 스마트폰에서 카메라 앞의 움직임이 새로고침 없이 보였습니다. |
| 원격 제어 | 스마트폰에서 잠금 → 해제 → 잠금을 누르자 LED가 빨강 → 초록 → 빨강으로 바뀌었습니다. |
| 상태 기록 | 화면을 다시 열어도 조작 시각과 현장·원격 구분이 남았습니다. |
| 현장 키패드 | 아두이노에 전원만 공급한 상태에서 오답은 잠금을 유지했고, 정답을 입력하면 초록 LED가 켜졌습니다. |
| 통신 복구 | USB를 분리하면 웹 조작 버튼이 비활성화되고, 다시 연결하면 현재 상태를 읽어 왔습니다. |

시험 환경은 라즈베리파이 5, IMX219 카메라, 아두이노 Uno, 4×4 키패드와 스마트폰입니다. 웹 이력의 ‘문 열림’과 ‘문 닫힘’은 각각 모형의 잠금 해제와 잠금 출력을 뜻합니다.

## 배선과 실행

1. 전원을 분리하고 [키패드 배선도](docs/keypad-wiring.png)와 [LED 배선도](docs/led-wiring.png)에 맞춰 연결합니다. 각 LED에 직렬 저항을 사용합니다.
2. [펌웨어 안내](firmware/README.md)에 따라 [스케치](firmware/doorlock_uno/doorlock_uno.ino)를 아두이노에 업로드합니다. 공개 예제의 실습용 PIN은 `1357`입니다. `#`으로 입력을 제출하고 `*`로 지웁니다.
3. 라즈베리파이에 카메라와 아두이노를 연결하고 [웹 서비스 실행 안내](pi/web/README.md)에 따라 카메라와 시리얼 포트를 확인합니다. 실행 안내의 주소는 각 실습 환경에 맞게 바꿉니다.
4. 승인된 스마트폰에서 Tailscale을 켜고 설정한 HTTPS 주소로 접속합니다. 영상과 연결 상태가 표시되면 잠금·해제 버튼과 LED를 함께 확인합니다.

| 연결 대상 | 아두이노 핀 |
|---|---|
| 키패드 왼쪽 헤더 위에서 아래로, S1이 왼쪽 위 | C4~C1 → D9, D8, D7, D6 · R1~R4 → D2, D3, D4, D5 |
| 빨간 LED · 초록 LED | D11 · D12, 공통 GND |
| 라즈베리파이 | USB 데이터 케이블, D0·D1은 시리얼 통신용으로 비워 둡니다. |

## 코드와 자동 시험

| 모듈 | 담당 기능 |
|---|---|
| [아두이노 펌웨어](firmware/) | 키패드 스캔, 입력 판정, LED 제어와 명령 회신 |
| [카메라](pi/camera/) | 640×480 MJPEG 영상 송출과 카메라 연결 복구 |
| [시리얼 통신](pi/serial_link/) | 요청·회신 대조, 재연결과 상태 동기화 |
| [웹 서비스](pi/web/) | 스마트폰 화면, 실시간 상태 알림과 SQLite 기록 |

공개 예제에서 파이썬 모의 장치 시험 45건과 펌웨어 호스트 시험 6건을 통과했습니다. 아래 명령은 저장소 최상위 폴더에서 실행합니다. 펌웨어 시험에는 CMake 3.20 이상과 C++11 컴파일러가 필요합니다.

```sh
python3 -B -m unittest pi.serial_link.test_link pi.web.test_web pi.camera.test_camera
cmake -S firmware/tests -B firmware/build-tests
cmake --build firmware/build-tests --config Release
ctest --test-dir firmware/build-tests -C Release --output-on-failure
```
