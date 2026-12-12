#ifndef DOORLOCK_TEST_ARDUINO_H
#define DOORLOCK_TEST_ARDUINO_H

#include <stdint.h>
#include <stddef.h>
#include <deque>
#include <string>

constexpr uint8_t INPUT = 0;
constexpr uint8_t OUTPUT = 1;
constexpr uint8_t INPUT_PULLUP = 2;
constexpr uint8_t LOW = 0;
constexpr uint8_t HIGH = 1;
constexpr uint8_t SERIAL_8N1 = 0x06;

void pinMode(uint8_t pin, uint8_t mode);
void digitalWrite(uint8_t pin, uint8_t value);
int digitalRead(uint8_t pin);
void delayMicroseconds(unsigned int duration);
uint32_t millis();

struct TestSerial {
  void begin(unsigned long baud, uint8_t format);
  int available() const;
  int availableForWrite() const;
  int read();
  size_t print(const char* value);
  size_t write(uint8_t value);
  size_t write(const uint8_t* data, size_t length);

  std::deque<uint8_t> rx;
  std::string tx;
  int used = 0;
  bool connected = true;
};

extern TestSerial Serial;

#endif
