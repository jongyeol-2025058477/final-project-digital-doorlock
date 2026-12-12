# Pi–Uno 시리얼 통신

`pi.serial_link`는 라즈베리파이에서 아두이노 USB 시리얼 포트를 열어 현재 상태, 원격 명령 회신과 키패드 이벤트를 전달한다. [프레임 판정 코드](protocol.py)와 [아두이노 스케치](../../firmware/doorlock_uno/doorlock_uno.ino)를 함께 참고한다.

## 실행 및 시험

저장소 루트에서 Python 3.9 이상으로 실행한다. 실물 포트 사용 시 서비스 환경에 다음 의존성을 설치한다. 포트 경로는 실행 환경에서 지정한다. 예를 들어 Raspberry Pi에서 `/dev/ttyACM0`를 사용할 수 있다.

```shell
python3 -m pip install -r pi/serial_link/requirements.txt
```

모의 포트 시험은 표준 라이브러리만 필요하다. 잠금·해제, 회신과 현장 이벤트의 순서, 프레임 검증, 시간 초과, 쓰기 오류, 단절·재연결, Uno 재부팅을 재현한다.

```shell
python3 -B -m unittest discover -s pi/serial_link -v
```

## 웹 서비스 API

```python
from pi.serial_link import SerialLink, State

link = SerialLink(port)
link.start()
# 웹 서비스 시작 시 별도 소비자가 link.events의 항목을 순서대로 처리한다.
# 첫 STATE 이벤트 이후 원격 요청을 보낼 수 있다.
pending = link.submit(State.UNLOCKED, before_send=save_request_rid_and_frame)
result = pending.result()
# 서비스 종료 시 link.close()를 호출한다.
```

- `submit(target, before_send=...)`은 `Future[CommandResult]`를 돌려준다. 대기 중 다른 조작은 `busy`로 끝나며, 포트를 사용할 수 없거나 동기화 중이면 `unknown`으로 끝난다. 서버의 비동기 핸들러에서는 `asyncio.wrap_future`로 대기할 수 있다. 접수된 명령의 Future는 이미 실행 상태다. 래퍼나 대기 중인 웹 요청을 취소해도 접수된 명령은 계속 처리되므로 결과 기록은 원래 Future에서 이어 간다.
- 웹 서비스는 `web_id` 중복 확인과 영속 기록을 맡는다. `before_send(rid, frame)`은 RID를 붙인 프레임을 실제 쓰기 전에 워커에서 한 번 호출한다. 여기서 웹 요청과 RID를 연결해 저장한다. 이 함수가 예외를 일으키면 쓰기를 건너뛰고 `before_send_failed`를 돌려준다.
- 워커는 진행 중인 Future에 등록된 완료 콜백을 직접 실행한다. 긴 작업은 다른 실행 환경에 넘긴다. 외부 스레드의 `close()`는 실행 중인 콜백과 포트 정리가 끝날 때까지 기다린다. 종료 전에 콜백이 필요로 하는 락을 해제한다.
- `CommandResult.status`는 `success`, `rejected`, `unknown`, `busy` 중 하나다. `rid`, `target`, `state`, `effect`, `error`, `sent_frame`, `received_frame`, `received_at`에서 요청과 회신을 대조할 수 있다. 프레임 문자열에는 줄 끝 문자가 들어가지 않으며, `sent_frame`은 포트가 전체 쓰기를 보고한 경우 채운다.
- `link.events`는 단일 소비자가 FIFO로 읽는 큐다. `LinkEvent.kind`는 `STATE`(조회), `OK`(정상 명령 회신), `KEYPAD`(현장 해제), `UNKNOWN`(확인 가능한 상태 상실)이다. 상태 변경 알림은 `KEYPAD` 또는 `effect == "CHANGED"`인 `OK`에서 생성한다. `KEYPAD` 이벤트의 `state`는 현장에서 적용된 해제 상태다. 동기화 전에는 이 이벤트를 기록하고 표시 상태는 `STATE`를 받을 때까지 확인 불가로 유지한다. `link.state`에서 현재 표시 상태를 읽을 수 있다.
- `received_at`은 Pi가 줄 끝을 포함한 데이터를 읽은 UTC 시각이다. 한 번의 읽기에 여러 줄이 포함될 수 있으므로 시각이 같은 이벤트도 큐에서 읽은 순서로 기록한다. 수신이 원인이 아닌 `UNKNOWN` 이벤트에는 수신 시각이 없다.
- 시간 초과, 오류, 재부팅 이후에는 `GET`으로 새 세션을 설정한다. 이전 `SET`은 자동 재전송하지 않으며 이후 동기화 결과가 이전 Future의 판정을 바꾸지 않는다. 포트 오류 뒤 1초 간격으로 재개방한다. 회신 제한은 포트 쓰기 시작부터 2초다.
- `SET` 쓰기 직전에는 읽을 수 있는 입력을 먼저 처리한다. 이때 `BOOT`로 세션이 무효화되면 이미 할당한 RID를 결과에 남기고 `sent_frame`을 비워 둔다. 같은 포트에서 재동기화하는 동안 수신 중인 줄을 이어서 읽으며, 포트를 닫으면 부분 줄을 비운다.
- 대응하는 요청이 없거나 기한이 지난 회신은 `pi.serial_link.link`의 DEBUG 로그에서 확인할 수 있다.

시험에서는 포트를 여는 인자 없는 `serial_factory`를 주입할 수 있다. 반환 장치는 `read`, `write`, `close` 및 `in_waiting`, `timeout`, `write_timeout`을 제공하며 입출력 오류는 `OSError`로 알린다. 실제 Uno의 응답과 USB 단절 후 복구는 실물 통합 시험에서 확인한다.
