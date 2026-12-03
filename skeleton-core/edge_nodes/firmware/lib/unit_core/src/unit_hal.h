// Hardware abstraction for the Unit core (design "Unit_Firmware").
//
// `unit_core` talks to the hardware only through these six interfaces. The ESP32 wiring
// (src/unit/main.cpp, task 14.3) implements them with LEDC PWM, the IR line array, the
// VL53L0X, the hazard/aux LEDs, the uptime clock, and esp-mqtt; the native host driver
// (src/host/, task 14.5) and the Unity tests implement them in memory.
//
// Threading contract (FreeRTOS tasks `reflex`, `motion`, `net`):
//   - IMotor::stop() MUST be safe to call from any task at any time, including while another
//     task is inside IMotor::drive(). It is the stop path of both the reflex and HALT, and it
//     must take effect within 1 ms.
//   - ITof is read only by the reflex task; ILine only by the motion task.
//   - IPublisher::publish() is called with the core lock held (so sequence numbers stay in
//     publish order) from the motion and net tasks. QoS 1 messages must be held by the
//     implementation until the connection is available (esp_mqtt_client_enqueue, 7.4).

#pragma once

#include <stddef.h>
#include <stdint.h>

namespace boneyard {
namespace unit {

// Differential drive. Wheel commands are in per mille of full power, -1000..1000.
class IMotor {
 public:
  virtual ~IMotor() = default;
  virtual void drive(int16_t left, int16_t right) = 0;
  // Thread-safe immediate stop with position held (PWM 0 / brake). See the threading contract.
  virtual void stop() = 0;
};

struct TofSample {
  enum class Kind : uint8_t { Valid, NoData, Error };
  Kind kind = Kind::NoData;
  uint16_t distance_mm = 0;  // meaningful when kind == Valid
};

// VL53L0X in continuous mode: `read` returns the latest sample without blocking.
class ITof {
 public:
  virtual ~ITof() = default;
  virtual TofSample read() = 0;
};

struct LineSample {
  bool detected = false;      // at least one IR sensor sees the line
  bool intersection = false;  // the cross line of a Grid Node is under the array
  int8_t offset = 0;          // line position, -100 (far left) .. 100 (far right), 0 = centred
};

class ILine {
 public:
  virtual ~ILine() = default;
  virtual LineSample read() = 0;
};

class ILeds {
 public:
  virtual ~ILeds() = default;
  virtual void set_hazard(bool on) = 0;
  virtual void set_aux(bool on) = 0;  // the AUX_ACTION pattern LED
};

class IClock {
 public:
  virtual ~IClock() = default;
  virtual uint64_t now_ms() = 0;  // monotonic device uptime
};

class IPublisher {
 public:
  virtual ~IPublisher() = default;
  // Returns false when the message was not accepted (QoS 0 while disconnected, outbox full).
  virtual bool publish(const char* topic, const char* payload, size_t length, uint8_t qos) = 0;
};

struct Hal {
  IMotor& motor;
  ITof& tof;
  ILine& line;
  ILeds& leds;
  IClock& clock;
  IPublisher& publisher;
};

}  // namespace unit
}  // namespace boneyard
