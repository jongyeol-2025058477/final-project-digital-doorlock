#ifndef DOORLOCK_KEYPAD_H
#define DOORLOCK_KEYPAD_H

#include <Arduino.h>
#include <string.h>

namespace keypad {

constexpr uint8_t rows[] = {2, 3, 4, 5};
constexpr uint8_t columns[] = {6, 7, 8, 9};
constexpr char keys[] = "123A456B789C*0#D";
constexpr char pin[] = "1357";
constexpr uint8_t pinLength = 4;
constexpr uint8_t debounceMs = 20;

constexpr bool isDigit(char value) {
  return value >= '0' && value <= '9';
}

static_assert(sizeof(pin) == pinLength + 1 && isDigit(pin[0]) &&
              isDigit(pin[1]) && isDigit(pin[2]) && isDigit(pin[3]),
              "The demonstration PIN must contain exactly four digits");

class Keypad {
 public:
  void begin() {
    for (uint8_t row : rows) {
      pinMode(row, INPUT_PULLUP);
    }
    for (uint8_t column : columns) {
      digitalWrite(column, LOW);
      pinMode(column, INPUT);
    }
  }

  // Returns true only when a complete, correct PIN was submitted.
  bool poll() {
    const uint16_t sample = scan();
    const uint32_t now = millis();
    if (sample != candidate_) {
      candidate_ = sample;
      candidateSince_ = now;
    }
    if (sample != 0 && (sample & (sample - 1)) != 0) {
      clearPin();
      blocked_ = true;
    }
    if (now - candidateSince_ < debounceMs) {
      return false;
    }
    if (sample == 0) {
      blocked_ = false;
    }
    if (sample == stable_) {
      return false;
    }
    stable_ = sample;
    if (sample == 0 || blocked_) {
      return false;
    }
    uint8_t index = 0;
    while ((sample & (uint16_t(1) << index)) == 0) {
      ++index;
    }
    return accept(keys[index]);
  }

 private:
  static uint16_t scan() {
    uint16_t pressed = 0;
    for (uint8_t column = 0; column < 4; ++column) {
      pinMode(columns[column], OUTPUT);
      delayMicroseconds(5);
      for (uint8_t row = 0; row < 4; ++row) {
        if (digitalRead(rows[row]) == LOW) {
          pressed |= uint16_t(1) << (4 * row + column);
        }
      }
      pinMode(columns[column], INPUT);
    }
    return pressed;
  }

  bool accept(char key) {
    if (key == '#') {
      const bool correct =
          length_ == pinLength && memcmp(entry_, pin, pinLength) == 0;
      clearPin();
      return correct;
    }
    if (key == '*') {
      clearPin();
    } else if (isDigit(key) && length_ <= pinLength) {
      if (length_ < pinLength) {
        entry_[length_] = key;
      }
      ++length_;  // Saturates one past pinLength to mark an invalid entry.
    }
    return false;
  }

  void clearPin() {
    length_ = 0;
  }

  char entry_[pinLength] = {};
  uint8_t length_ = 0;
  uint16_t candidate_ = 0;
  uint16_t stable_ = 0;
  uint32_t candidateSince_ = 0;
  bool blocked_ = false;
};

}  // namespace keypad

#endif
