# Arduino Uno 도어락 모형 펌웨어

[아두이노 스케치](doorlock_uno/)는 키패드 입력과 USB 시리얼 명령을 받아 두 LED로 잠금 상태를 표시한다. [키패드 연결 그림](../docs/keypad-wiring.png)과 [LED 연결 그림](../docs/led-wiring.png)에서 실제 단자와 연결 위치를 확인할 수 있다.

| 용도 | Uno 핀 |
| --- | --- |
| 키패드 R1–R4, 내부 풀업 | D2–D5 |
| 키패드 C1–C4, 선택한 열만 LOW | D6–D9 |
| 잠금 적색 LED, 해제 녹색 LED | D11, D12 |
| Pi USB 시리얼, 9600 baud 8N1 | D0/RX, D1/TX 외부 결선 없이 예약 |

[Keypad.h](doorlock_uno/Keypad.h)의 `pin`에 모형 실습용 숫자 네 자리를 설정한다. `#`는 제출, `*`는 초기화다. A–D는 무시한다. 키 상태와 복수 키 뒤의 전체 해제에는 20 ms 디바운스를 적용한다. 복수 키가 검출되면 즉시 입력을 지운다. 시리얼은 PIN과 오답 입력을 전송하지 않는다.

부팅 시 적색 LED를 켜고 `BOOT`를 보낸다. 유효한 원격 `SET`과 현장 정답 PIN은 같은 LED 전환 함수를 사용한다. 현장 입력에 따른 해제는 UART 송신 여유와 관계없이 LED에 즉시 반영된다. Pi가 연결되지 않아 수신하지 못한 현장 이벤트는 재연결 시 재전송하지 않으며, 새 세션의 `GET`으로 현재 LED 상태를 조회한다.

## Uno 빌드 재현

Arduino CLI **1.3.1**, 보드 패키지 **arduino:avr 1.8.6**, Uno FQBN **arduino:avr:uno** (ATmega328P, 16 MHz)를 사용한다. Arduino AVR 코어와 컴파일러에 포함된 표준 라이브러리만 사용한다. 저장소 루트에서 실행한다.

```sh
arduino-cli core update-index
arduino-cli core install arduino:avr@1.8.6
arduino-cli compile --warnings all --fqbn arduino:avr:uno firmware/doorlock_uno
```

Apple Silicon에서 코어에 포함된 Intel용 컴파일러가 실행되지 않으면 [osx-cross/avr](https://github.com/osx-cross/homebrew-avr)의 네이티브 AVR 도구를 사용할 수 있다. `avr-gcc`, `avr-g++`와 AVR Binutils가 있는 디렉터리를 `PATH`에 추가하고 다음 명령을 실행한다.

```sh
arduino-cli compile --warnings all --fqbn arduino:avr:uno --build-property compiler.path= firmware/doorlock_uno
```

검증 환경은 macOS ARM64, AVR GCC **14.4.0**, AVR Binutils 패키지 **2.47_1**이다. Uno 빌드에서 프로그램 저장 공간 **3508/32256 B**, 전역 데이터 **437/2048 B**를 사용했다. `--warnings all`에서 Arduino AVR 코어의 `new.cpp`에 미사용 매개변수 경고 4개가 표시됐다.

## 호스트 회귀 시험

CMake 3.20 이상과 C++11을 지원하는 호스트 컴파일러를 사용한다. 시험은 Arduino API를 모의 호출해 실제 스케치의 GPIO와 UART 동작을 검증한다. 명령에서 `firmware/build-tests`는 출력 경로이며 임시 디렉터리로 바꿀 수 있다.

```sh
cmake -S firmware/tests -B firmware/build-tests
cmake --build firmware/build-tests --config Release
ctest --test-dir firmware/build-tests -C Release --output-on-failure
```

| 시험 | 관찰 항목 |
| --- | --- |
| `remote` | 초기 잠금·BOOT, 조회, 원격 양방향 LED 전환 및 전환 순서, 멱등 명령 및 미동기화 세션 거부 |
| `retries` | 현재 세션 GET, 원래 OK 재전송, 순번 충돌·과거 순번 거부, 새 세션으로 교체 |
| `framing` | CRLF, 잘못된·길이 초과 프레임 무시, 부분 프레임 조립과 파서 복구 |
| `keypad` | 정답 PIN, 오답·길이 오류, 초기화, A–D 무시, 바운스와 길게 누르기 |
| `multi_key` | 복수 키 때 입력 지우기, 전체 해제까지 입력 억제, 밀리초 카운터 래핑 |
| `disconnect` | Pi 단절과 송신 버퍼 포화 시 현장 LED 전환, 이벤트 순서, 재연결 후 현재 상태 복구 |

회귀 시험에서는 공개 예시 PIN을 사용한다. 실물 점검은 [프로젝트 소개의 검증 결과](../README.md#실물-검증-결과)를 참고한다.
