// BONE-YARD hardware-free Unit core. See unit_core.h for the task model and concurrency rules.

#include "unit_core.h"

#include <string.h>

namespace boneyard {
namespace unit {

using contract::AuxPattern;
using contract::EndAction;
using contract::Error;
using contract::FaultCause;
using contract::FlightLevel;
using contract::Node;
using contract::RejectReason;
using contract::TopicKind;
using contract::UnitCmd;
using contract::UnitStatus;

namespace {

uint8_t node_column(Node n) { return static_cast<uint8_t>(n) / 4; }
uint8_t node_row(Node n) { return static_cast<uint8_t>(n) % 4; }

Heading rotate(Heading h, uint8_t quarters_right) {
  return static_cast<Heading>((static_cast<uint8_t>(h) + quarters_right) % 4);
}

int16_t clamp_speed(int32_t v) {
  if (v > 1000) return 1000;
  if (v < -1000) return -1000;
  return static_cast<int16_t>(v);
}

void copy_id(char* dst, const char* src) {
  strncpy(dst, src, contract::kCommandIdMaxLen);
  dst[contract::kCommandIdMaxLen] = '\0';
}

// AUX patterns: durations in ms, alternating LED on / off, starting with on (7.8).
const uint16_t kBeacon[] = {250, 250, 250, 250};
const uint16_t kStrobe[] = {50, 50, 50, 50, 50, 50, 50, 50, 50, 50,
                            50, 50, 50, 50, 50, 50, 50, 50, 50, 50};
const uint16_t kSos[] = {100, 100, 100, 100, 100, 300,   // . . .
                         300, 100, 300, 100, 300, 300,   // - - -
                         100, 100, 100, 100, 100, 100};  // . . .

struct PatternSteps {
  const uint16_t* steps;
  size_t count;
};

PatternSteps pattern_steps(AuxPattern p) {
  switch (p) {
    case AuxPattern::Beacon: return {kBeacon, sizeof kBeacon / sizeof kBeacon[0]};
    case AuxPattern::Strobe: return {kStrobe, sizeof kStrobe / sizeof kStrobe[0]};
    case AuxPattern::Sos: return {kSos, sizeof kSos / sizeof kSos[0]};
  }
  return {kBeacon, 0};
}

}  // namespace

bool heading_between(Node from, Node to, Heading& out) {
  if (!contract::nodes_adjacent(from, to)) return false;
  if (node_column(from) == node_column(to)) {
    out = node_row(to) > node_row(from) ? Heading::North : Heading::South;
  } else {
    out = node_column(to) > node_column(from) ? Heading::East : Heading::West;
  }
  return true;
}

uint32_t aux_pattern_duration_ms(AuxPattern p) {
  const PatternSteps s = pattern_steps(p);
  uint32_t total = 0;
  for (size_t i = 0; i < s.count; ++i) total += s.steps[i];
  return total;
}

bool aux_pattern_led_on(AuxPattern p, uint32_t elapsed_ms) {
  const PatternSteps s = pattern_steps(p);
  uint32_t t = 0;
  for (size_t i = 0; i < s.count; ++i) {
    t += s.steps[i];
    if (elapsed_ms < t) return i % 2 == 0;
  }
  return false;
}

// ---------------------------------------------------------------------------------------------

UnitCore::UnitCore(const UnitConfig& config, const Hal& hal) : cfg_(config), hal_(hal) {
  contract::format_unit_topic(cfg_.unit_id, TopicKind::UnitCmd, cmd_topic_, sizeof cmd_topic_);
  contract::format_unit_topic(cfg_.unit_id, TopicKind::Event, event_topic_, sizeof event_topic_);
  contract::format_unit_topic(cfg_.unit_id, TopicKind::Telemetry, telemetry_topic_,
                              sizeof telemetry_topic_);
  node_ = cfg_.home_node;
  target_ = cfg_.home_node;
  facing_ = cfg_.home_heading;
}

void UnitCore::begin() {
  hal_.motor.stop();
  Lock lock(mutex_);
  const uint64_t now = hal_.clock.now_ms();
  boot_ms_ = now;
  status_ = UnitStatus::Idle;
  holding_ = false;
  node_ = cfg_.home_node;
  target_ = cfg_.home_node;
  facing_ = cfg_.home_heading;
  clear_edge_locked();
  fl_ = FlightLevel::none();
  hazard_ = false;
  clear_route_locked();
  phase_ = Phase::None;
  aux_playing_ = false;
  aux_led_ = false;
  connected_ = false;
  lost_since_ms_ = now;
  telemetry_sent_ = false;
  moving_.store(false);
  halt_requested_.store(false);
  reflex_fault_.store(false);
  hal_.leds.set_hazard(false);
  hal_.leds.set_aux(false);
}

// --- reflex task -------------------------------------------------------------------------------

void UnitCore::reflex_tick() {
  const uint64_t now = hal_.clock.now_ms();
  const TofSample sample = hal_.tof.read();
  const bool valid = sample.kind == TofSample::Kind::Valid;
  if (valid) {
    tof_last_valid_ms_ = now;
    tof_ever_valid_ = true;
  }
  if (!moving_.load()) return;

  // The "no valid reading" window starts at the later of the last valid sample and the moment
  // this task first saw the current MOVING period.
  const uint32_t epoch = motion_epoch_.load();
  if (epoch != reflex_epoch_seen_) {
    reflex_epoch_seen_ = epoch;
    reflex_window_start_ms_ = now;
  }

  bool fault = false;
  FaultCause cause = FaultCause::TofObstacle;
  if (valid) {
    if (sample.distance_mm < kObstacleStopMm) fault = true;  // 7.3
  } else {
    uint64_t since = reflex_window_start_ms_;
    if (tof_ever_valid_ && tof_last_valid_ms_ > since) since = tof_last_valid_ms_;
    if (now - since > kTofInvalidLimitMs) {  // 7.9
      fault = true;
      cause = FaultCause::TofError;
    }
  }
  if (!fault) return;

  // Stop first, then post. The motor write does not wait for any lock.
  if (!reflex_fault_.load()) {
    reflex_cause_.store(static_cast<uint8_t>(cause));
    reflex_fault_.store(true);
  }
  hal_.motor.stop();

  Lock lock(mutex_, std::try_to_lock);
  if (lock.owns_lock()) service_reflex_locked();
}

void UnitCore::service_reflex_locked() {
  if (!reflex_fault_.load()) return;
  const FaultCause cause = static_cast<FaultCause>(reflex_cause_.load());
  reflex_fault_.store(false);
  if (status_ == UnitStatus::Moving) fault_locked(cause);  // 7.4
}

// --- motion task -------------------------------------------------------------------------------

void UnitCore::motion_tick() {
  // A pending HALT owns the motor; the HALT drops the Route as soon as it has the lock.
  if (halt_requested_.load()) return;
  Lock lock(mutex_);
  if (halt_requested_.load()) return;
  service_reflex_locked();
  const uint64_t now = hal_.clock.now_ms();
  update_aux_locked(now);
  if (status_ != UnitStatus::Moving) return;

  if (!connected_ && now - lost_since_ms_ > kMqttLossHoldMs) {  // 7.6
    enter_hold_locked();
    return;
  }
  step_motion_locked(now);
}

void UnitCore::step_motion_locked(uint64_t now) {
  const LineSample s = hal_.line.read();
  if (!s.detected) {
    if (now - line_seen_ms_ > kLineLostLimitMs) {  // 7.10
      fault_locked(FaultCause::LineLost);
      return;
    }
  } else {
    line_seen_ms_ = now;
  }

  if (phase_ == Phase::Turn) {
    const int8_t off = s.offset;
    const bool centered = s.detected && (off < 0 ? -off : off) <= cfg_.center_band;
    if (!centered) {
      left_center_ = true;
    } else if (left_center_) {
      left_center_ = false;
      facing_ = rotate(facing_, turn_right_ ? quarters_per_crossing_
                                            : static_cast<uint8_t>(4 - quarters_per_crossing_));
      if (crossings_left_ > 0) --crossings_left_;
    }
    if (crossings_left_ == 0) {
      phase_ = Phase::Drive;
      intersection_armed_ = false;
    } else {
      const int16_t v = cfg_.turn_speed;
      drive_guarded(turn_right_ ? v : static_cast<int16_t>(-v),
                    turn_right_ ? static_cast<int16_t>(-v) : v);
      return;
    }
  }

  if (phase_ == Phase::Drive) {
    if (!s.intersection) intersection_armed_ = true;
    if (intersection_armed_ && s.intersection) {
      arrive_locked();
      return;
    }
    int32_t corr = 0;
    if (s.detected) corr = static_cast<int32_t>(s.offset) * cfg_.steer_gain_x10 / 10;
    drive_guarded(clamp_speed(cfg_.cruise_speed + corr), clamp_speed(cfg_.cruise_speed - corr));
  }
}

void UnitCore::drive_guarded(int16_t left, int16_t right) {
  if (stop_pending()) return;
  hal_.motor.drive(left, right);
  // A HALT or reflex stop raced with this write: its flag was raised before its stop(), so
  // seeing it here means the stop may have been overwritten. Stop again.
  if (stop_pending()) hal_.motor.stop();
}

void UnitCore::update_aux_locked(uint64_t now) {
  if (!aux_playing_) return;
  const uint32_t elapsed = static_cast<uint32_t>(now - aux_start_ms_);
  if (elapsed >= aux_pattern_duration_ms(aux_pattern_)) {
    aux_playing_ = false;
    if (aux_led_) hal_.leds.set_aux(false);
    aux_led_ = false;
    size_t len = 0;
    const Error err =
        contract::build_aux_done(header_locked(), aux_cmd_id_, buf_, sizeof buf_, len);
    publish_event_locked(err, len);  // 7.8
    return;
  }
  const bool on = aux_pattern_led_on(aux_pattern_, elapsed);
  if (on != aux_led_) {
    aux_led_ = on;
    hal_.leds.set_aux(on);
  }
}

// --- route follower ----------------------------------------------------------------------------

void UnitCore::set_edge_locked(Node a, Node b) {
  if (!contract::format_edge_id(a, b, edge_id_, sizeof edge_id_)) edge_id_[0] = '\0';
}

void UnitCore::clear_route_locked() {
  mode_ = MotionMode::None;
  waypoint_count_ = 0;
  leg_index_ = 0;
  rejoin_ = false;
}

void UnitCore::enter_moving_locked() {
  status_ = UnitStatus::Moving;
  holding_ = false;
  line_seen_ms_ = hal_.clock.now_ms();
  motion_epoch_.fetch_add(1);
  moving_.store(true);
}

void UnitCore::leave_moving_locked() {
  moving_.store(false);
  hal_.motor.stop();
}

void UnitCore::begin_turn_locked(uint8_t quarter_turns_right, uint8_t quarters_per_crossing) {
  // quarter_turns_right: 1 = right, 2 = U-turn (pivots right), 3 = left.
  phase_ = Phase::Turn;
  turn_right_ = quarter_turns_right != 3;
  quarters_per_crossing_ = quarters_per_crossing;
  crossings_left_ = quarter_turns_right == 2 ? static_cast<uint8_t>(2 / quarters_per_crossing) : 1;
  left_center_ = false;
}

void UnitCore::begin_leg_locked(uint8_t index) {
  leg_index_ = index;
  target_ = waypoints_[index];
  set_edge_locked(node_, target_);
  Heading want = facing_;
  heading_between(node_, target_, want);
  const uint8_t quarters =
      static_cast<uint8_t>((static_cast<uint8_t>(want) + 4 - static_cast<uint8_t>(facing_)) % 4);
  if (quarters == 0) {
    phase_ = Phase::Drive;
    intersection_armed_ = false;
  } else {
    begin_turn_locked(quarters, 1);  // at a Node every quarter turn passes a branch line
  }
}

void UnitCore::arrive_locked() {
  node_ = target_;
  clear_edge_locked();
  if (mode_ == MotionMode::Recover) {  // 10.4
    leave_moving_locked();
    clear_route_locked();
    phase_ = Phase::None;
    status_ = UnitStatus::Idle;
    size_t len = 0;
    const Error err = contract::build_recovered(header_locked(), node_, buf_, sizeof buf_, len);
    publish_event_locked(err, len);
    return;
  }
  if (rejoin_) {
    // Back at the Route's first waypoint after a mid-Edge hold: no NODE_REACHED.
    rejoin_ = false;
    if (waypoint_count_ <= 1) {
      complete_route_locked();
    } else {
      begin_leg_locked(1);
    }
    return;
  }
  size_t len = 0;
  const Error err = contract::build_node_reached(header_locked(), node_, buf_, sizeof buf_, len);
  publish_event_locked(err, len);  // 7.1
  const uint8_t next = static_cast<uint8_t>(leg_index_ + 1);
  if (next >= waypoint_count_) {
    complete_route_locked();
  } else {
    begin_leg_locked(next);
  }
}

void UnitCore::complete_route_locked() {
  leave_moving_locked();
  clear_route_locked();
  clear_edge_locked();
  phase_ = Phase::None;
  status_ = UnitStatus::Idle;
  holding_ = false;
  // 7.12: keep the Route's Flight_Level only for HOLD; null after LAND or a ground Route.
  fl_ = (end_action_ == EndAction::Land || !route_fl_.present) ? FlightLevel::none() : route_fl_;
  size_t len = 0;
  const Error err = contract::build_route_complete(header_locked(), route_cmd_id_, node_, buf_,
                                                   sizeof buf_, len);
  publish_event_locked(err, len);
}

void UnitCore::fault_locked(FaultCause cause) {
  hal_.motor.stop();
  moving_.store(false);
  clear_route_locked();  // edge_id_, target_ (far Node) and the follower phase are kept
  status_ = UnitStatus::Faulted;
  holding_ = false;
  hazard_ = true;
  hal_.leds.set_hazard(true);
  size_t len = 0;
  const Error err = contract::build_fault_obstacle(header_locked(), edge_id_, node_, fl_, cause,
                                                   buf_, sizeof buf_, len);
  publish_event_locked(err, len);  // QoS 1, held while disconnected (7.4)
}

void UnitCore::enter_hold_locked() {
  leave_moving_locked();
  clear_route_locked();  // remaining waypoints discarded (7.6)
  status_ = UnitStatus::Idle;
  holding_ = true;
}

// --- commands ----------------------------------------------------------------------------------

void UnitCore::handle_message(const char* topic, const char* payload, size_t length) {
  if (topic == nullptr || strcmp(topic, cmd_topic_) != 0) return;
  contract::UnitCommand cmd;
  const Error err = contract::parse_unit_command(topic, payload, length, cmd);
  if (!err.ok()) {
    if (cmd.has_command_id) {
      Lock lock(mutex_);
      service_reflex_locked();
      reject_locked(cmd.command_id, RejectReason::Schema);  // 7.2
    }
    return;
  }
  handle_command(cmd);
}

void UnitCore::handle_command(const contract::UnitCommand& cmd) {
  if (cmd.unit_id != cfg_.unit_id) return;
  if (cmd.cmd == UnitCmd::Halt) {
    halt(cmd.command_id);
    return;
  }
  Lock lock(mutex_);
  service_reflex_locked();
  if (cmd.cmd == UnitCmd::Recover) {
    if (status_ != UnitStatus::Faulted) {
      reject_locked(cmd.command_id, RejectReason::NotFaulted);  // 10.5
    } else {
      start_recover_locked();
    }
    return;
  }
  if (status_ == UnitStatus::Faulted) {
    reject_locked(cmd.command_id, RejectReason::UnitFaulted);  // 7.5
    return;
  }
  if (status_ == UnitStatus::Moving) {
    reject_locked(cmd.command_id, RejectReason::Busy);  // 7.2
    return;
  }
  if (cmd.cmd == UnitCmd::AuxAction) {
    start_aux_locked(cmd);
  } else {
    start_route_locked(cmd);
  }
}

void UnitCore::reject_locked(const char* command_id, RejectReason reason) {
  size_t len = 0;
  const Error err =
      contract::build_cmd_rejected(header_locked(), command_id, reason, buf_, sizeof buf_, len);
  publish_event_locked(err, len);
}

void UnitCore::start_route_locked(const contract::UnitCommand& cmd) {
  const uint8_t n = cmd.waypoint_count;
  if (n == 0 || n > contract::kMaxWaypoints) {
    reject_locked(cmd.command_id, RejectReason::Schema);
    return;
  }
  if (cmd.waypoints[0] != node_) {
    reject_locked(cmd.command_id, RejectReason::NotAtStart);
    return;
  }
  for (uint8_t i = 1; i < n; ++i) {
    if (!contract::nodes_adjacent(cmd.waypoints[i - 1], cmd.waypoints[i])) {
      reject_locked(cmd.command_id, RejectReason::NotAdjacent);
      return;
    }
  }

  // Accepted (7.1, 7.12).
  for (uint8_t i = 0; i < n; ++i) waypoints_[i] = cmd.waypoints[i];
  waypoint_count_ = n;
  mode_ = MotionMode::Route;
  copy_id(route_cmd_id_, cmd.command_id);
  route_fl_ = cmd.flight_level;
  end_action_ = cmd.end_action;
  fl_ = cmd.flight_level;
  rejoin_ = false;

  const bool held_mid_edge = holding_ && on_edge_locked();
  holding_ = false;
  if (held_mid_edge) {
    // Held on Edge node_ -> target_ after an MQTT loss (7.6), processed by the IDLE rules.
    if (phase_ == Phase::Turn) {
      // Still on the intersection of node_, part way through a turn: start from the Node.
      clear_edge_locked();
    } else if (n >= 2 && cmd.waypoints[1] == target_) {
      // Already heading along the first leg: keep driving to its far Node.
      leg_index_ = 1;
      phase_ = Phase::Drive;
      enter_moving_locked();
      return;
    } else {
      // Turn around on the Edge and drive back to node_, then follow the Route from there.
      rejoin_ = true;
      leg_index_ = 0;
      target_ = node_;
      begin_turn_locked(2, 2);  // mid-Edge: one line re-acquisition per half turn
      enter_moving_locked();
      return;
    }
  }

  clear_edge_locked();
  if (n == 1) {
    complete_route_locked();  // single-waypoint ROUTE completes at the current Node
    return;
  }
  begin_leg_locked(1);
  enter_moving_locked();
}

void UnitCore::start_aux_locked(const contract::UnitCommand& cmd) {
  const uint8_t bit = static_cast<uint8_t>(1u << static_cast<uint8_t>(cmd.pattern));
  if ((cfg_.aux_patterns & bit) == 0) {
    reject_locked(cmd.command_id, RejectReason::UnsupportedPattern);  // 7.11
    return;
  }
  if (on_edge_locked() || aux_playing_) {
    reject_locked(cmd.command_id, RejectReason::Busy);  // 7.8: only while IDLE at a Node
    return;
  }
  aux_playing_ = true;
  aux_pattern_ = cmd.pattern;
  copy_id(aux_cmd_id_, cmd.command_id);
  aux_start_ms_ = hal_.clock.now_ms();
  aux_led_ = true;
  hal_.leds.set_aux(true);
}

void UnitCore::start_recover_locked() {
  hazard_ = false;
  hal_.leds.set_hazard(false);
  if (!on_edge_locked()) {
    // FAULTED with no known Edge (not reachable through the rules above): recover in place.
    status_ = UnitStatus::Idle;
    size_t len = 0;
    const Error err = contract::build_recovered(header_locked(), node_, buf_, sizeof buf_, len);
    publish_event_locked(err, len);
    return;
  }
  // 10.4: finish the Edge to the far Node at the held Flight_Level, reflex active. The
  // follower phase is resumed where it stopped (a turn at the near Node, or driving).
  mode_ = MotionMode::Recover;
  waypoint_count_ = 0;
  rejoin_ = false;
  if (phase_ == Phase::None) phase_ = Phase::Drive;
  if (phase_ == Phase::Drive) intersection_armed_ = false;
  enter_moving_locked();
}

void UnitCore::halt(const char* command_id) {
  // Stop first (thread-safe, no lock), then let the motion task see the request.
  halt_requested_.store(true);
  hal_.motor.stop();
  Lock lock(mutex_);
  service_reflex_locked();
  apply_halt_locked(command_id);
  halt_requested_.store(false);
}

void UnitCore::apply_halt_locked(const char* command_id) {
  moving_.store(false);
  hal_.motor.stop();
  clear_route_locked();  // discard the remaining waypoints (7.14)
  if (status_ == UnitStatus::Faulted) {
    // 7.17: stays FAULTED, propulsion stopped, hazard LEDs lit.
  } else if (on_edge_locked()) {
    // 7.16: on an Edge (moving, mid-Edge hold, or a RECOVER leg): FAULTED halted there, far
    // Node (target_) remembered for RECOVER, no FAULT_OBSTACLE.
    status_ = UnitStatus::Faulted;
    hazard_ = true;
    hal_.leds.set_hazard(true);
  } else {
    status_ = UnitStatus::Idle;  // 7.15: at a Node, Flight_Level kept
    phase_ = Phase::None;
  }
  holding_ = false;
  size_t len = 0;
  const Error err = contract::build_halted(header_locked(), command_id, node_, edge_id_, fl_,
                                           buf_, sizeof buf_, len);
  publish_event_locked(err, len);
}

// --- net task ----------------------------------------------------------------------------------

void UnitCore::net_tick() {
  Lock lock(mutex_);
  service_reflex_locked();
  if (!connected_) return;  // QoS 0 telemetry is not queued while disconnected
  const uint64_t now = hal_.clock.now_ms();
  if (telemetry_sent_ && now - last_telemetry_ms_ < kTelemetryPeriodMs) return;
  telemetry_sent_ = true;
  last_telemetry_ms_ = now;
  contract::Telemetry t;
  t.unit_id = cfg_.unit_id;
  t.seq = seq_;
  t.ts_ms = now - boot_ms_;
  t.node = node_;
  t.edge_id = edge_id_;
  t.status = status_;
  t.battery_pct = battery_pct_;
  t.flight_level = fl_;
  size_t len = 0;
  const Error err = contract::build_telemetry(t, buf_, sizeof buf_, len);
  if (!err.ok()) return;
  if (hal_.publisher.publish(telemetry_topic_, buf_, len, 0)) ++seq_;
}

void UnitCore::set_connected(bool connected) {
  Lock lock(mutex_);
  if (connected_ && !connected) lost_since_ms_ = hal_.clock.now_ms();
  connected_ = connected;
}

void UnitCore::set_battery_pct(uint8_t pct) {
  Lock lock(mutex_);
  battery_pct_ = pct > 100 ? 100 : pct;
}

contract::EventHeader UnitCore::header_locked() {
  contract::EventHeader h;
  h.unit_id = cfg_.unit_id;
  h.seq = seq_;
  h.ts_ms = hal_.clock.now_ms() - boot_ms_;
  return h;
}

void UnitCore::publish_event_locked(const Error& err, size_t length) {
  if (!err.ok()) return;
  if (hal_.publisher.publish(event_topic_, buf_, length, 1)) ++seq_;
}

Snapshot UnitCore::snapshot() {
  Lock lock(mutex_);
  Snapshot s;
  s.status = status_;
  s.holding = holding_;
  s.node = node_;
  memcpy(s.edge_id, edge_id_, sizeof s.edge_id);
  s.far_node = target_;
  s.flight_level = fl_;
  s.hazard = hazard_;
  s.aux_playing = aux_playing_;
  s.battery_pct = battery_pct_;
  s.mode = mode_;
  s.phase = phase_;
  s.facing = facing_;
  if (mode_ == MotionMode::Route && waypoint_count_ > leg_index_) {
    s.waypoints_remaining = static_cast<uint8_t>(waypoint_count_ - leg_index_);
  }
  s.seq = seq_;
  s.connected = connected_;
  return s;
}

}  // namespace unit
}  // namespace boneyard
