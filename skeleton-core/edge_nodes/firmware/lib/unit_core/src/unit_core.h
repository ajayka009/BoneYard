// BONE-YARD hardware-free Unit core (design "Unit_Firmware", Requirements 7, 10.4, 10.5).
//
// Pure C++17 on top of the HAL in unit_hal.h and the message contract in lib/contract. The
// same core runs on the ESP32 (src/unit/, task 14.3) and on the host (src/host/, task 14.5).
// The Python simulator (virtual_hardware/sim_unit.py) implements the same rules.
//
// Entry points and the FreeRTOS task that calls each one:
//
//   reflex_tick()      reflex task, every 10 ms (must be <= 20 ms, 7.3). Reads the ToF and, on
//                      a sample < 100 mm or no valid sample for more than 50 ms while MOVING,
//                      calls IMotor::stop() directly and posts the fault (7.3, 7.9).
//   motion_tick()      motion task, every 5 ms. Line following, intersections, turns,
//                      NODE_REACHED / ROUTE_COMPLETE / RECOVERED, line lost > 300 ms (7.10),
//                      MQTT-loss hold after 2 s (7.6), AUX patterns and AUX_DONE (7.8).
//   net_tick()         net task, often (>= 1 Hz). Telemetry once per second while connected.
//   handle_message()   net task, MQTT receive callback: parse with lib/contract and dispatch.
//   handle_command()   an already parsed command (host driver, tests).
//   halt()             HALT in every Unit_Status (7.14-7.17), called from the receive callback.
//   set_connected()    net task, MQTT connect / disconnect events.
//
// Concurrency: the state machine is guarded by one internal mutex. The two stop paths do not
// wait for it: reflex_tick() and halt() first call the thread-safe IMotor::stop() and raise an
// atomic flag (`reflex_fault_`, `halt_requested_`). motion_tick() checks both flags before and
// after every motor write, so a tick that is already running cannot restart the motor, and a
// tick that starts while a HALT is pending drops out without moving; the HALT then drops the
// Route under the lock. A posted reflex fault is applied (FAULTED + FAULT_OBSTACLE) by the
// reflex itself when the lock is free, or else by the next locked entry point.
//
// One sequence counter is shared by telemetry and events and advances by one for every
// message the publisher accepts (7.7).

#pragma once

#include <stddef.h>
#include <stdint.h>

#include <atomic>
#include <mutex>

#include "contract.h"
#include "unit_hal.h"

namespace boneyard {
namespace unit {

// Timing rules (Requirement 7).
constexpr uint32_t kReflexPeriodMaxMs = 20;       // 7.3: ToF sampled at least every 20 ms
constexpr uint16_t kObstacleStopMm = 100;         // 7.3: stop below 100 mm
constexpr uint32_t kTofInvalidLimitMs = 50;       // 7.9: no valid reading for more than 50 ms
constexpr uint32_t kLineLostLimitMs = 300;        // 7.10: no line for more than 300 ms
constexpr uint32_t kMqttLossHoldMs = 2000;        // 7.6: connection lost for more than 2 s
constexpr uint32_t kTelemetryPeriodMs = 1000;     // 7.7

// Facing on the Grid. North = towards higher rows (A1 -> A2), East = towards higher columns
// (A1 -> B1).
enum class Heading : uint8_t { North, East, South, West };

// AUX pattern support mask bits (1 << AuxPattern).
constexpr uint8_t kAllAuxPatterns = 0x07;

struct UnitConfig {
  contract::UnitId unit_id = contract::UnitId::Unit1;
  contract::Node home_node = contract::Node::A1;  // provisioned Home_Node (NVS)
  Heading home_heading = Heading::North;          // facing when parked at the Home_Node
  int16_t cruise_speed = 450;   // per mille, line following
  int16_t turn_speed = 350;     // per mille, pivot turns
  int16_t steer_gain_x10 = 3;   // wheel correction = offset * gain / 10
  uint8_t center_band = 15;     // |offset| at or below this counts as centred on a line
  uint8_t aux_patterns = kAllAuxPatterns;  // supported AUX_ACTION patterns (7.11)
};

enum class MotionMode : uint8_t { None, Route, Recover };
enum class Phase : uint8_t { None, Turn, Drive };

// Observable state, for the host driver, the conformance adapters, and tests.
struct Snapshot {
  contract::UnitStatus status = contract::UnitStatus::Idle;  // reported Unit_Status
  bool holding = false;           // MQTT-loss hold (reported as IDLE, 7.6)
  contract::Node node = contract::Node::A1;  // last Node reached
  char edge_id[8] = {0};          // current Edge_ID, "" when stopped at a Node
  contract::Node far_node = contract::Node::A1;  // Node travelled toward (valid with edge_id)
  contract::FlightLevel flight_level;
  bool hazard = false;
  bool aux_playing = false;
  uint8_t battery_pct = 100;
  MotionMode mode = MotionMode::None;
  Phase phase = Phase::None;
  Heading facing = Heading::North;
  uint8_t waypoints_remaining = 0;  // waypoints still to reach in the current Route
  uint32_t seq = 0;                 // next sequence number
  bool connected = false;
};

class UnitCore {
 public:
  UnitCore(const UnitConfig& config, const Hal& hal);
  UnitCore(const UnitCore&) = delete;
  UnitCore& operator=(const UnitCore&) = delete;

  // Boot: IDLE at the Home_Node, propulsion stopped, LEDs off, null Flight_Level.
  void begin();

  void reflex_tick();
  void motion_tick();
  void net_tick();

  // A payload received on `topic`. Payloads for another Unit's topic are ignored. A payload
  // that fails the contract is answered with CMD_REJECTED SCHEMA when its command id can be
  // read (7.2); a HALT goes straight to halt().
  void handle_message(const char* topic, const char* payload, size_t length);
  void handle_command(const contract::UnitCommand& cmd);
  void halt(const char* command_id);

  void set_connected(bool connected);
  void set_battery_pct(uint8_t pct);

  Snapshot snapshot();

 private:
  using Lock = std::unique_lock<std::mutex>;

  // Locked helpers (the caller holds mutex_).
  void service_reflex_locked();
  void reject_locked(const char* command_id, contract::RejectReason reason);
  void start_route_locked(const contract::UnitCommand& cmd);
  void start_aux_locked(const contract::UnitCommand& cmd);
  void start_recover_locked();
  void apply_halt_locked(const char* command_id);
  void begin_leg_locked(uint8_t index);
  void begin_turn_locked(uint8_t quarter_turns_right, uint8_t quarters_per_crossing);
  void enter_moving_locked();
  void leave_moving_locked();
  void arrive_locked();
  void complete_route_locked();
  void fault_locked(contract::FaultCause cause);
  void enter_hold_locked();
  void update_aux_locked(uint64_t now);
  void step_motion_locked(uint64_t now);
  void drive_guarded(int16_t left, int16_t right);
  void clear_route_locked();
  void set_edge_locked(contract::Node a, contract::Node b);
  void clear_edge_locked() { edge_id_[0] = '\0'; }
  bool on_edge_locked() const { return edge_id_[0] != '\0'; }
  contract::EventHeader header_locked();
  void publish_event_locked(const contract::Error& err, size_t length);
  bool stop_pending() const { return halt_requested_.load() || reflex_fault_.load(); }

  UnitConfig cfg_;
  Hal hal_;
  char cmd_topic_[contract::kMaxTopicLen + 1] = {0};
  char event_topic_[contract::kMaxTopicLen + 1] = {0};
  char telemetry_topic_[contract::kMaxTopicLen + 1] = {0};

  std::mutex mutex_;

  // Cross-task flags (lock-free).
  std::atomic<bool> halt_requested_{false};
  std::atomic<bool> reflex_fault_{false};
  std::atomic<uint8_t> reflex_cause_{0};
  std::atomic<bool> moving_{false};
  std::atomic<uint32_t> motion_epoch_{0};

  // Reflex-task state (touched only by reflex_tick).
  uint32_t reflex_epoch_seen_ = 0;
  uint64_t reflex_window_start_ms_ = 0;
  uint64_t tof_last_valid_ms_ = 0;
  bool tof_ever_valid_ = false;

  // Guarded by mutex_.
  uint64_t boot_ms_ = 0;
  uint32_t seq_ = 0;
  contract::UnitStatus status_ = contract::UnitStatus::Idle;
  bool holding_ = false;
  contract::Node node_ = contract::Node::A1;
  char edge_id_[8] = {0};
  contract::Node target_ = contract::Node::A1;  // Node travelled toward on the current Edge
  Heading facing_ = Heading::North;
  contract::FlightLevel fl_;
  bool hazard_ = false;
  uint8_t battery_pct_ = 100;

  // Current motion (ROUTE or RECOVER leg).
  MotionMode mode_ = MotionMode::None;
  contract::Node waypoints_[contract::kMaxWaypoints] = {};
  uint8_t waypoint_count_ = 0;
  uint8_t leg_index_ = 0;    // index of the waypoint being travelled to
  bool rejoin_ = false;      // driving back to node_ after an MQTT-loss hold mid-Edge
  char route_cmd_id_[contract::kCommandIdMaxLen + 1] = {0};
  contract::FlightLevel route_fl_;
  contract::EndAction end_action_ = contract::EndAction::Hold;

  // Follower state.
  Phase phase_ = Phase::None;
  bool turn_right_ = true;
  uint8_t crossings_left_ = 0;
  uint8_t quarters_per_crossing_ = 1;
  bool left_center_ = false;
  bool intersection_armed_ = false;
  uint64_t line_seen_ms_ = 0;

  // Link.
  bool connected_ = false;
  uint64_t lost_since_ms_ = 0;
  bool telemetry_sent_ = false;
  uint64_t last_telemetry_ms_ = 0;

  // AUX pattern.
  bool aux_playing_ = false;
  contract::AuxPattern aux_pattern_ = contract::AuxPattern::Beacon;
  char aux_cmd_id_[contract::kCommandIdMaxLen + 1] = {0};
  uint64_t aux_start_ms_ = 0;
  bool aux_led_ = false;

  char buf_[contract::kMaxPayloadBytes + 1] = {0};
};

// Helpers shared with the host driver and tests.
bool heading_between(contract::Node from, contract::Node to, Heading& out);
// Total duration of an AUX pattern in ms, and whether its LED is on `elapsed_ms` into it.
uint32_t aux_pattern_duration_ms(contract::AuxPattern p);
bool aux_pattern_led_on(contract::AuxPattern p, uint32_t elapsed_ms);

}  // namespace unit
}  // namespace boneyard
