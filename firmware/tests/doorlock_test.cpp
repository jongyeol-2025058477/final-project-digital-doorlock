#include <array>
#include <cstdlib>
#include <cstring>
#include <iostream>
#include <limits>
#include <utility>
#include <vector>
#include "Arduino.h"

void setup();
void loop();

#define CHECK(condition)                                                      \
  do {                                                                        \
    if (!(condition)) {                                                       \
      std::cerr << __func__ << ':' << __LINE__ << ": " << #condition << '\n';  \
      std::exit(1);                                                           \
    }                                                                         \
  } while (false)

TestSerial Serial;

namespace {

std::array<uint8_t, 14> modes = {};
std::array<uint8_t, 14> levels = {};
std::vector<std::pair<uint8_t, uint8_t>> ledWrites;
uint32_t now = 0;
uint16_t held = 0;
bool drainTx = true;

const std::string session = "A1B2C3D4E5F60718:";
const std::string nextSession = "0123456789ABCDEF:";
const std::string event = "EVENT KEYPAD UNLOCKED\n";

void tick(unsigned int ms = 1) {
  while (ms-- > 0) {
    if (drainTx) {
      Serial.used = 0;
    }
    ++now;
    loop();
    for (uint8_t pin = 6; pin <= 9; ++pin) {
      CHECK(modes[pin] == INPUT);
      CHECK(levels[pin] == LOW);
    }
  }
}

uint16_t keyMask(char key) {
  const std::string mapping = "123A456B789C*0#D";
  const auto index = mapping.find(key);
  CHECK(index != std::string::npos);
  return uint16_t(1) << index;
}

void type(const std::string& keys) {
  for (char key : keys) {
    held = keyMask(key);
    tick(30);
    held = 0;
    tick(30);
  }
}

void receive(const std::string& bytes) {
  Serial.rx.insert(Serial.rx.end(), bytes.begin(), bytes.end());
}

void expectTx(const std::string& reply) {
  if (Serial.tx != reply) {
    std::cerr << "Expected serial output [" << reply << "] but got ["
              << Serial.tx << "]\n";
    std::exit(1);
  }
  Serial.tx.clear();
}

void expectExchange(const std::string& command, const std::string& reply) {
  receive(command);
  tick(20);
  expectTx(reply);
}

void expectLeds(bool locked) {
  CHECK(modes[11] == OUTPUT && modes[12] == OUTPUT);
  CHECK(levels[11] == (locked ? HIGH : LOW));
  CHECK(levels[12] == (locked ? LOW : HIGH));
}

void expectTransition(bool locked) {
  CHECK(ledWrites.size() == 2);
  CHECK(ledWrites[0] == std::make_pair(uint8_t(locked ? 12 : 11), LOW));
  CHECK(ledWrites[1] == std::make_pair(uint8_t(locked ? 11 : 12), HIGH));
  ledWrites.clear();
  expectLeds(locked);
}

void remoteTransitions() {
  expectExchange("SET " + session + "00000001 UNLOCKED\n",
                 "ERR " + session + "00000001 UNSYNC\n");
  expectLeds(true);
  expectExchange("GET " + session + "00000000\r\n",
                 "STATE " + session + "00000000 LOCKED\n");
  expectExchange("SET " + session + "00000001 UNLOCKED\n",
                 "OK " + session + "00000001 UNLOCKED CHANGED\n");
  expectTransition(false);
  expectExchange("SET " + session + "00000002 LOCKED\n",
                 "OK " + session + "00000002 LOCKED CHANGED\n");
  expectTransition(true);
  expectExchange("SET " + session + "00000003 LOCKED\n",
                 "OK " + session + "00000003 LOCKED UNCHANGED\n");
  CHECK(ledWrites.empty());
  expectExchange("SET " + nextSession + "00000001 UNLOCKED\n",
                 "ERR " + nextSession + "00000001 UNSYNC\n");
  expectLeds(true);
}

void retriesAndSessions() {
  expectExchange("GET " + session + "00000000\n",
                 "STATE " + session + "00000000 LOCKED\n");
  expectExchange("SET " + session + "FFFFFFFE UNLOCKED\n",
                 "OK " + session + "FFFFFFFE UNLOCKED CHANGED\n");
  expectExchange("SET " + session + "FFFFFFFF LOCKED\n",
                 "OK " + session + "FFFFFFFF LOCKED CHANGED\n");
  type("1357#");
  expectTx(event);
  expectLeds(false);
  ledWrites.clear();

  expectExchange("GET " + session + "00000000\n",
                 "STATE " + session + "00000000 UNLOCKED\n");
  expectExchange("SET " + session + "FFFFFFFF LOCKED\n",
                 "OK " + session + "FFFFFFFF LOCKED CHANGED\n");
  expectExchange("SET " + session + "FFFFFFFF UNLOCKED\n",
                 "ERR " + session + "FFFFFFFF ID_CONFLICT\n");
  expectExchange("SET " + session + "FFFFFFFE LOCKED\n",
                 "ERR " + session + "FFFFFFFE STALE\n");
  CHECK(ledWrites.empty());
  expectLeds(false);

  expectExchange("GET " + nextSession + "00000000\n",
                 "STATE " + nextSession + "00000000 UNLOCKED\n");
  expectExchange("SET " + session + "FFFFFFFF LOCKED\n",
                 "ERR " + session + "FFFFFFFF UNSYNC\n");
  expectExchange("SET " + nextSession + "00000001 LOCKED\n",
                 "OK " + nextSession + "00000001 LOCKED CHANGED\n");
  expectTransition(true);
}

void framing() {
  expectExchange("GET " + session + "00000000\n",
                 "STATE " + session + "00000000 LOCKED\n");
  const std::string unlock = "SET " + session + "00000001 UNLOCKED";

  const std::string malformed[] = {
      "\n", "\r\n", " \n", unlock + "\r\r\n", unlock + " \n",
      "sET " + session + "00000001 UNLOCKED\n",
      "SET a1B2C3D4E5F60718:00000001 UNLOCKED\n",
      "SET " + session + "00000000 UNLOCKED\n",
      "SET  " + session + "00000001 UNLOCKED\n",
      "SET\t" + session + "00000001 UNLOCKED\n",
      "SET " + session + "0000001 UNLOCKED\n",
      "SET " + session + "0000000G UNLOCKED\n",
      "SET A1B2C3D4E5F60718;00000001 UNLOCKED\n",
      "SET " + session + "00000001 unlockED\n",
      "SET " + session + "00000001 UNKNOWN\n",
      "GET " + nextSession + "00000001\n",
      unlock + std::string(1, '\0') + "\n",
      unlock + std::string(64 - unlock.size(), 'X') + "\n",
      std::string(64, 'X') + unlock + "\n",
  };
  for (const auto& bytes : malformed) {
    expectExchange(bytes, "");
    expectLeds(true);
    CHECK(ledWrites.empty());
  }
  expectExchange(unlock.substr(0, 12), "");
  expectExchange(unlock.substr(12) + "\r\n",
                 "OK " + session + "00000001 UNLOCKED CHANGED\n");
  expectTransition(false);
}

void keypadInputs() {
  type("#135#13570#1359#1357*#");
  expectTx("");
  CHECK(ledWrites.empty());
  expectLeds(true);

  held = keyMask('9');
  tick(5);  // Ignore a transient that would otherwise corrupt the next PIN.
  held = 0;
  tick(30);
  held = keyMask('1');
  tick(200);
  held = 0;
  tick(30);
  type("A3B5C7D#");
  expectTransition(false);
  expectTx(event);
  type("1357#");
  CHECK(ledWrites.empty());
  expectTx("");
  expectLeds(false);
}

void multiKeyAndRollover() {
  type("13");
  held = keyMask('5') | keyMask('7');
  tick(3);  // Even a brief ambiguous sample invalidates the current entry.
  held = keyMask('5');
  tick(30);
  held = 0;
  tick(5);  // A brief release must not rearm the keypad.
  held = keyMask('7');
  tick(30);
  held = 0;
  tick(30);
  type("#");
  CHECK(ledWrites.empty());
  expectLeds(true);
  expectTx("");

  now = std::numeric_limits<uint32_t>::max() - 10;
  type("1357#");
  expectTransition(false);
  expectTx(event);
}

void disconnectedAndCongested() {
  expectExchange("GET " + session + "00000000\n",
                 "STATE " + session + "00000000 LOCKED\n");
  expectExchange("SET " + session + "00000001 UNLOCKED", "");
  Serial.connected = false;
  type("1350#");
  expectLeds(true);
  CHECK(ledWrites.empty());
  type("1357#");
  expectTransition(false);
  expectTx("");

  Serial.connected = true;
  expectExchange("!\nGET " + nextSession + "00000000\n",
                 "STATE " + nextSession + "00000000 UNLOCKED\n");
  // Recovery while locked catches accidental completion of a partial command.
  expectExchange("SET " + nextSession + "00000001 LOCKED\n",
                 "OK " + nextSession + "00000001 LOCKED CHANGED\n");
  expectTransition(true);
  expectExchange("SET " + nextSession + "00000002 UNLOCKED", "");
  expectExchange("!\nGET " + session + "00000000\n",
                 "STATE " + session + "00000000 LOCKED\n");

  drainTx = false;
  Serial.used = 63;
  receive("SET " + session + "00000001 LOCKED\n");
  type("1357#");
  expectTransition(false);
  expectTx("");
  CHECK(!Serial.rx.empty());

  drainTx = true;
  tick(20);
  expectTx(event + "OK " + session + "00000001 LOCKED CHANGED\n");
  expectTransition(true);
}

}  // namespace

void pinMode(uint8_t pin, uint8_t mode) {
  modes.at(pin) = mode;
  if (pin >= 6 && pin <= 9 && mode == OUTPUT) {
    CHECK(levels.at(pin) == LOW);
    for (uint8_t other = 6; other <= 9; ++other) {
      CHECK(other == pin || modes.at(other) == INPUT);
    }
  }
}

void digitalWrite(uint8_t pin, uint8_t value) {
  levels.at(pin) = value;
  if (pin == 11 || pin == 12) {
    ledWrites.emplace_back(pin, value);
    CHECK(levels[11] == LOW || levels[12] == LOW);
  }
}

int digitalRead(uint8_t pin) {
  CHECK(pin >= 2 && pin <= 5 && modes.at(pin) == INPUT_PULLUP);
  for (uint8_t column = 0; column < 4; ++column) {
    if (modes[6 + column] == OUTPUT &&
        (held & (uint16_t(1) << (4 * (pin - 2) + column))) != 0) {
      return LOW;
    }
  }
  return HIGH;
}

void delayMicroseconds(unsigned int duration) {
  CHECK(duration <= 10);
}

uint32_t millis() {
  return now;
}

void TestSerial::begin(unsigned long baud, uint8_t format) {
  CHECK(baud == 9600 && format == SERIAL_8N1);
  expectLeds(true);
}

int TestSerial::available() const {
  return int(rx.size());
}

int TestSerial::availableForWrite() const {
  return 63 - used;
}

int TestSerial::read() {
  CHECK(!rx.empty());
  const int value = rx.front();
  rx.pop_front();
  return value;
}

size_t TestSerial::print(const char* value) {
  return write(reinterpret_cast<const uint8_t*>(value), std::strlen(value));
}

size_t TestSerial::write(uint8_t value) {
  return write(&value, 1);
}

size_t TestSerial::write(const uint8_t* data, size_t length) {
  CHECK(length <= size_t(availableForWrite()));
  used += int(length);
  if (connected) {
    tx.append(reinterpret_cast<const char*>(data), length);
  }
  return length;
}

int main(int argc, char** argv) {
  CHECK(argc == 2);
  const std::pair<const char*, void (*)()> cases[] = {
      {"remote", remoteTransitions},
      {"retries", retriesAndSessions},
      {"framing", framing},
      {"keypad", keypadInputs},
      {"multi_key", multiKeyAndRollover},
      {"disconnect", disconnectedAndCongested},
  };
  for (const auto& test : cases) {
    if (std::strcmp(argv[1], test.first) == 0) {
      setup();
      expectTransition(true);
      expectTx("BOOT\n");
      test.second();
      return 0;
    }
  }
  std::cerr << "Unknown test " << argv[1] << '\n';
  return 1;
}
