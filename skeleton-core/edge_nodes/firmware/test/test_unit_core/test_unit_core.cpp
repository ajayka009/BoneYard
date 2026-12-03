// Unity tests for lib/unit_core with in-memory HAL fakes (Requirements 7, 10.4, 10.5).
// Run with `pio test -e native`. Timing-boundary cases (49/51 ms, 299/301 ms) are in task 14.6.
#include <ArduinoJson.h>
#include <unity.h>
#include <stdio.h>
#include <string.h>
#include <string>
#include <vector>

#include "contract.h"
#include "unit_core.h"

using namespace boneyard;
using namespace boneyard::unit;
using contract::Node;
using contract::UnitStatus;

namespace {

// --- fakes -------------------------------------------------------------------------------------

struct FakeMotor : IMotor {
  int16_t left = 0, right = 0;
  bool running = false;
  int stops = 0;
  void drive(int16_t l, int16_t r) override {
    left = l;
    right = r;
    running = l != 0 || r != 0;
  }
  void stop() override {
    left = right = 0;
    running = false;
    ++stops;
  }
};

struct FakeTof : ITof {
  TofSample sample{TofSample::Kind::Valid, 500};
  TofSample read() override { return sample; }
};

struct FakeLine : ILine {
  LineSample sample{true, true, 0};  // parked on an intersection
  LineSample read() override { return sample; }
};

struct FakeLeds : ILeds {
  bool hazard = false, aux = false;
  int aux_on_count = 0;
  void set_hazard(bool on) override { hazard = on; }
  void set_aux(bool on) override {
    if (on && !aux) ++aux_on_count;
    aux = on;
  }
};

struct FakeClock : IClock {
  uint64_t now = 1000;
  uint64_t now_ms() override { return now; }
};

struct Message {
  std::string topic;
  JsonDocument doc;
  uint8_t qos;
};

struct FakePublisher : IPublisher {
  bool connected = true;
  std::vector<Message> sent;
  bool publish(const char* topic, const char* payload, size_t length, uint8_t qos) override {
    if (qos == 0 && !connected) return false;
    Message m;
    m.topic = topic;
    m.qos = qos;
    deserializeJson(m.doc, payload, length);
    sent.push_back(std::move(m));
    return true;
  }
};

struct Rig {
  FakeMotor motor;
  FakeTof tof;
  FakeLine line;
  FakeLeds leds;
  FakeClock clock;
  FakePublisher pub;
  UnitConfig cfg;
  UnitCore* core = nullptr;

  explicit Rig(Node home = Node::A1, Heading heading = Heading::North,
               uint8_t patterns = kAllAuxPatterns) {
    cfg.unit_id = contract::UnitId::Unit1;
    cfg.home_node = home;
    cfg.home_heading = heading;
    cfg.aux_patterns = patterns;
    core = new UnitCore(cfg, Hal{motor, tof, line, leds, clock, pub});
    core->begin();
    core->set_connected(true);
  }
  ~Rig() { delete core; }

  void tick(int n = 1) {
    for (int i = 0; i < n; ++i) {
      clock.now += 5;
      core->reflex_tick();
      core->motion_tick();
    }
  }
  void send(const std::string& json) {
    core->handle_message("fleet/units/unit1/cmd", json.data(), json.size());
  }
  void route(const char* id, const char* waypoints, const char* extra = "") {
    send(std::string("{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"") +
         id + "\",\"cmd\":\"ROUTE\",\"waypoints\":[" + waypoints + "]" + extra + "}");
  }
  void simple(const char* id, const char* cmd, const char* extra = "") {
    send(std::string("{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"") +
         id + "\",\"cmd\":\"" + cmd + "\"" + extra + "}");
  }
  // Pivot until the follower leaves the Turn phase (one line re-acquisition per crossing).
  void finish_turn() {
    for (int guard = 0; guard < 8 && core->snapshot().phase == Phase::Turn; ++guard) {
      line.sample = {true, false, 80};
      tick();
      line.sample = {true, false, 0};
      tick();
    }
  }
  // Follow the line along the current Edge and arrive at its far intersection.
  void drive_leg() {
    finish_turn();
    line.sample = {true, false, 5};
    tick(4);
    line.sample = {true, true, 0};
    tick();
  }
  Snapshot snap() { return core->snapshot(); }
  std::vector<const Message*> events() {
    std::vector<const Message*> out;
    for (const auto& m : pub.sent)
      if (m.topic == "fleet/units/unit1/event") out.push_back(&m);
    return out;
  }
  const Message* last_event() {
    auto e = events();
    return e.empty() ? nullptr : e.back();
  }
  std::string last_type() {
    const Message* m = last_event();
    return m ? std::string(m->doc["type"].as<const char*>()) : std::string();
  }
  size_t count_type(const char* type) {
    size_t n = 0;
    for (const auto* m : events())
      if (strcmp(m->doc["type"].as<const char*>(), type) == 0) ++n;
    return n;
  }
};

void assert_reason(Rig& r, const char* id, const char* reason) {
  const Message* m = r.last_event();
  TEST_ASSERT_NOT_NULL(m);
  TEST_ASSERT_EQUAL_STRING("CMD_REJECTED", m->doc["type"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING(id, m->doc["command_id"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING(reason, m->doc["reason"].as<const char*>());
}

void assert_seq_consecutive(Rig& r) {
  for (size_t i = 0; i < r.pub.sent.size(); ++i) {
    TEST_ASSERT_EQUAL_UINT32(i, r.pub.sent[i].doc["seq"].as<uint32_t>());
  }
}

}  // namespace

void setUp() {}
void tearDown() {}

// --- 7.1, 7.7: route follower ----------------------------------------------------------------

void test_route_executes_with_node_events() {
  Rig r;  // A1 facing North
  r.route("r-1", "\"A1\",\"A2\",\"B2\"");
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Moving, s.status);
  TEST_ASSERT_EQUAL_STRING("A1_A2", s.edge_id);
  TEST_ASSERT_EQUAL(Phase::Drive, s.phase);  // already facing North

  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("NODE_REACHED", r.last_type().c_str());
  TEST_ASSERT_EQUAL_STRING("A2", r.last_event()->doc["node"].as<const char*>());
  s = r.snap();
  TEST_ASSERT_EQUAL_STRING("A2_B2", s.edge_id);
  TEST_ASSERT_EQUAL(Phase::Turn, s.phase);  // North -> East is a right turn
  r.tick();
  TEST_ASSERT_TRUE(r.motor.left > 0 && r.motor.right < 0);  // pivot right

  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("ROUTE_COMPLETE", r.last_type().c_str());
  TEST_ASSERT_EQUAL_STRING("r-1", r.last_event()->doc["command_id"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("B2", r.last_event()->doc["node"].as<const char*>());
  s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Idle, s.status);
  TEST_ASSERT_EQUAL(Node::B2, s.node);
  TEST_ASSERT_EQUAL_STRING("", s.edge_id);
  TEST_ASSERT_EQUAL(Heading::East, s.facing);
  TEST_ASSERT_FALSE(r.motor.running);
  assert_seq_consecutive(r);
}

void test_single_waypoint_route_completes_at_once() {
  Rig r;
  r.route("r-1", "\"A1\"", ",\"flight_level_ft\":150");
  TEST_ASSERT_EQUAL_STRING("ROUTE_COMPLETE", r.last_type().c_str());
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Idle, s.status);
  TEST_ASSERT_TRUE(s.flight_level == contract::FlightLevel::feet(150));
}

// --- 7.2, 7.5, 10.5: rejections leave the Unit unchanged ---------------------------------------

void test_rejections() {
  Rig r;
  r.route("r-1", "\"A2\",\"A3\"");
  assert_reason(r, "r-1", "NOT_AT_START");
  r.route("r-2", "\"A1\",\"B2\"");
  assert_reason(r, "r-2", "NOT_ADJACENT");
  r.route("r-3", "\"A1\",\"Z9\"");
  assert_reason(r, "r-3", "SCHEMA");
  r.simple("r-4", "RECOVER");
  assert_reason(r, "r-4", "NOT_FAULTED");
  TEST_ASSERT_EQUAL(UnitStatus::Idle, r.snap().status);
  TEST_ASSERT_FALSE(r.motor.running);

  r.route("r-5", "\"A1\",\"A2\"");
  r.tick(2);
  TEST_ASSERT_TRUE(r.motor.running);
  r.route("r-6", "\"A1\",\"A2\"");
  assert_reason(r, "r-6", "BUSY");
  r.simple("r-7", "AUX_ACTION", ",\"pattern\":\"BEACON\"");
  assert_reason(r, "r-7", "BUSY");
  TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
  TEST_ASSERT_TRUE(r.motor.running);

  // Another Unit's topic is ignored.
  const size_t before = r.pub.sent.size();
  const std::string other =
      "{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit2\",\"command_id\":\"x-1\","
      "\"cmd\":\"HALT\"}";
  r.core->handle_message("fleet/units/unit2/cmd", other.data(), other.size());
  TEST_ASSERT_EQUAL(before, r.pub.sent.size());
  assert_seq_consecutive(r);
}

// --- 7.3, 7.4, 7.5, 10.4: obstacle reflex, FAULTED, RECOVER ------------------------------------

void test_obstacle_fault_and_recover() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\",\"A3\"", ",\"flight_level_ft\":300");
  r.tick(2);
  r.tof.sample = {TofSample::Kind::Valid, 80};
  r.core->reflex_tick();  // reflex alone stops the motor and applies the fault
  TEST_ASSERT_FALSE(r.motor.running);
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Faulted, s.status);
  TEST_ASSERT_TRUE(r.leds.hazard);
  TEST_ASSERT_EQUAL_STRING("FAULT_OBSTACLE", r.last_type().c_str());
  const Message* f = r.last_event();
  TEST_ASSERT_EQUAL_STRING("A1_A2", f->doc["edge_id"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("TOF_OBSTACLE", f->doc["cause"].as<const char*>());
  TEST_ASSERT_EQUAL(300, f->doc["flight_level_ft"].as<int>());
  TEST_ASSERT_EQUAL(1, f->qos);

  r.tick(3);
  TEST_ASSERT_FALSE(r.motor.running);
  r.route("r-2", "\"A1\",\"A2\"");
  assert_reason(r, "r-2", "UNIT_FAULTED");
  r.simple("r-3", "AUX_ACTION", ",\"pattern\":\"SOS\"");
  assert_reason(r, "r-3", "UNIT_FAULTED");

  r.tof.sample = {TofSample::Kind::Valid, 600};
  r.simple("r-4", "RECOVER");
  s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Moving, s.status);
  TEST_ASSERT_FALSE(r.leds.hazard);
  TEST_ASSERT_TRUE(s.flight_level == contract::FlightLevel::feet(300));
  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("RECOVERED", r.last_type().c_str());
  TEST_ASSERT_EQUAL_STRING("A2", r.last_event()->doc["node"].as<const char*>());
  s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Idle, s.status);
  TEST_ASSERT_EQUAL(Node::A2, s.node);
  TEST_ASSERT_FALSE(r.motor.running);
  TEST_ASSERT_EQUAL(0, r.count_type("NODE_REACHED"));  // remaining waypoints were discarded
  assert_seq_consecutive(r);
}

// --- 7.9, 7.10: ToF error and line lost --------------------------------------------------------

void test_tof_error_and_line_lost_fault() {
  {
    Rig r;
    r.route("r-1", "\"A1\",\"A2\"");
    r.tof.sample = {TofSample::Kind::Error, 0};
    r.tick(5);  // 25 ms
    TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
    r.tick(8);  // > 50 ms without a valid sample
    TEST_ASSERT_EQUAL(UnitStatus::Faulted, r.snap().status);
    TEST_ASSERT_EQUAL_STRING("TOF_ERROR", r.last_event()->doc["cause"].as<const char*>());
  }
  {
    Rig r;
    r.route("r-1", "\"A1\",\"A2\"");
    r.line.sample = {false, false, 0};
    r.tick(40);  // 200 ms
    TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
    r.tick(25);  // > 300 ms without the line
    TEST_ASSERT_EQUAL(UnitStatus::Faulted, r.snap().status);
    TEST_ASSERT_EQUAL_STRING("LINE_LOST", r.last_event()->doc["cause"].as<const char*>());
    TEST_ASSERT_TRUE(r.leds.hazard);
    TEST_ASSERT_FALSE(r.motor.running);
  }
}

// --- 7.14-7.17: HALT in every Unit_Status ------------------------------------------------------

void test_halt_idle_at_node() {
  Rig r;
  r.route("r-1", "\"A1\"", ",\"flight_level_ft\":150");
  r.simple("h-1", "HALT");
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Idle, s.status);
  TEST_ASSERT_FALSE(r.leds.hazard);
  const Message* m = r.last_event();
  TEST_ASSERT_EQUAL_STRING("HALTED", m->doc["type"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("h-1", m->doc["command_id"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("A1", m->doc["node"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("", m->doc["edge_id"].as<const char*>());
  TEST_ASSERT_EQUAL(150, m->doc["flight_level_ft"].as<int>());
  TEST_ASSERT_EQUAL(1, m->qos);
}

void test_halt_moving_on_edge_then_recover_and_halt_again() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\",\"B2\"", ",\"flight_level_ft\":300");
  r.drive_leg();  // at A2, turning onto A2_B2
  r.tick();
  TEST_ASSERT_TRUE(r.motor.running);
  r.simple("h-1", "HALT");
  TEST_ASSERT_FALSE(r.motor.running);
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Faulted, s.status);
  TEST_ASSERT_TRUE(r.leds.hazard);
  TEST_ASSERT_EQUAL_STRING("A2_B2", s.edge_id);
  TEST_ASSERT_EQUAL(Node::B2, s.far_node);
  TEST_ASSERT_EQUAL_STRING("A2_B2", r.last_event()->doc["edge_id"].as<const char*>());
  TEST_ASSERT_EQUAL(300, r.last_event()->doc["flight_level_ft"].as<int>());
  TEST_ASSERT_EQUAL(0, r.count_type("FAULT_OBSTACLE"));
  r.tick(4);
  TEST_ASSERT_FALSE(r.motor.running);  // the Route was dropped

  // Already FAULTED: stays FAULTED and still answers HALTED (7.17).
  r.simple("h-2", "HALT");
  TEST_ASSERT_EQUAL(UnitStatus::Faulted, r.snap().status);
  TEST_ASSERT_EQUAL_STRING("HALTED", r.last_type().c_str());

  // RECOVER resumes the turn and the Edge; a HALT on the RECOVER leg faults on the same Edge.
  r.simple("r-2", "RECOVER");
  TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
  r.finish_turn();
  r.line.sample = {true, false, 0};
  r.tick(2);
  r.simple("h-3", "HALT");
  s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Faulted, s.status);
  TEST_ASSERT_EQUAL_STRING("A2_B2", s.edge_id);
  r.simple("r-3", "RECOVER");
  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("RECOVERED", r.last_type().c_str());
  TEST_ASSERT_EQUAL(Node::B2, r.snap().node);
  TEST_ASSERT_EQUAL(Heading::East, r.snap().facing);
  TEST_ASSERT_EQUAL(0, r.count_type("FAULT_OBSTACLE"));
  assert_seq_consecutive(r);
}

// --- 7.6: MQTT-loss hold -----------------------------------------------------------------------

void test_mqtt_loss_hold_and_halt_in_hold() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\",\"A3\"");
  r.tick(2);
  r.pub.connected = false;
  r.core->set_connected(false);
  r.line.sample = {true, false, 0};
  r.tick(380);  // 1.9 s: still moving
  TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
  r.tick(30);  // > 2 s
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Idle, s.status);
  TEST_ASSERT_TRUE(s.holding);
  TEST_ASSERT_EQUAL_STRING("A1_A2", s.edge_id);
  TEST_ASSERT_EQUAL(0, s.waypoints_remaining);
  TEST_ASSERT_FALSE(r.motor.running);

  r.pub.connected = true;
  r.core->set_connected(true);
  r.tick(10);
  TEST_ASSERT_FALSE(r.motor.running);  // keeps holding until a command arrives
  r.simple("h-1", "HALT");
  s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Faulted, s.status);  // held mid-Edge
  TEST_ASSERT_FALSE(s.holding);
  TEST_ASSERT_EQUAL_STRING("A1_A2", r.last_event()->doc["edge_id"].as<const char*>());
}

void test_mqtt_loss_hold_then_route_continues_forward() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\",\"A3\"");
  r.tick(2);
  r.core->set_connected(false);
  r.line.sample = {true, false, 0};
  r.tick(410);
  TEST_ASSERT_TRUE(r.snap().holding);
  r.core->set_connected(true);
  r.route("r-2", "\"A1\",\"A2\"");  // processed by the IDLE rules
  TEST_ASSERT_EQUAL(UnitStatus::Moving, r.snap().status);
  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("ROUTE_COMPLETE", r.last_type().c_str());
  TEST_ASSERT_EQUAL_STRING("r-2", r.last_event()->doc["command_id"].as<const char*>());
  TEST_ASSERT_EQUAL(Node::A2, r.snap().node);
}

void test_mqtt_loss_hold_then_route_back_through_start() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\"");
  r.tick(2);
  r.core->set_connected(false);
  r.line.sample = {true, false, 0};
  r.tick(410);
  TEST_ASSERT_TRUE(r.snap().holding);
  r.core->set_connected(true);
  r.route("r-2", "\"A1\",\"B1\"");  // turn around on A1_A2, rejoin A1, then turn East
  Snapshot s = r.snap();
  TEST_ASSERT_EQUAL(UnitStatus::Moving, s.status);
  TEST_ASSERT_EQUAL(Phase::Turn, s.phase);
  TEST_ASSERT_EQUAL_STRING("A1_A2", s.edge_id);
  r.drive_leg();  // U-turn, back to A1 (no NODE_REACHED)
  TEST_ASSERT_EQUAL(0, r.count_type("NODE_REACHED"));
  s = r.snap();
  TEST_ASSERT_EQUAL(Heading::South, s.facing);
  TEST_ASSERT_EQUAL_STRING("A1_B1", s.edge_id);
  r.drive_leg();
  TEST_ASSERT_EQUAL_STRING("ROUTE_COMPLETE", r.last_type().c_str());
  TEST_ASSERT_EQUAL(Node::B1, r.snap().node);
  TEST_ASSERT_EQUAL(Heading::East, r.snap().facing);
}

// --- 7.12: Flight_Level ------------------------------------------------------------------------

void test_flight_level_rule() {
  Rig r;
  r.route("r-1", "\"A1\",\"A2\"", ",\"flight_level_ft\":300,\"end_action\":\"HOLD\"");
  TEST_ASSERT_TRUE(r.snap().flight_level == contract::FlightLevel::feet(300));
  r.drive_leg();
  TEST_ASSERT_TRUE(r.snap().flight_level == contract::FlightLevel::feet(300));
  r.route("r-2", "\"A2\",\"A1\"", ",\"flight_level_ft\":150,\"end_action\":\"LAND\"");
  TEST_ASSERT_TRUE(r.snap().flight_level == contract::FlightLevel::feet(150));
  r.drive_leg();  // U-turn at A2, then back to A1
  TEST_ASSERT_EQUAL_STRING("ROUTE_COMPLETE", r.last_type().c_str());
  TEST_ASSERT_FALSE(r.snap().flight_level.present);
  r.route("r-3", "\"A1\"", ",\"flight_level_ft\":150");
  TEST_ASSERT_TRUE(r.snap().flight_level == contract::FlightLevel::feet(150));
  r.route("r-4", "\"A1\"");
  TEST_ASSERT_FALSE(r.snap().flight_level.present);
}

// --- 7.8, 7.11: AUX patterns -------------------------------------------------------------------

void test_aux_pattern_and_aux_done() {
  Rig r(Node::A1, Heading::North, kAllAuxPatterns & ~(1u << 2));  // no SOS
  r.simple("a-1", "AUX_ACTION", ",\"pattern\":\"SOS\"");
  assert_reason(r, "a-1", "UNSUPPORTED_PATTERN");
  TEST_ASSERT_FALSE(r.leds.aux);

  r.simple("a-2", "AUX_ACTION", ",\"pattern\":\"BEACON\"");
  TEST_ASSERT_TRUE(r.leds.aux);
  r.simple("a-3", "AUX_ACTION", ",\"pattern\":\"STROBE\"");
  assert_reason(r, "a-3", "BUSY");
  r.tick(100);  // 500 ms
  TEST_ASSERT_EQUAL(0, r.count_type("AUX_DONE"));
  TEST_ASSERT_TRUE(r.leds.aux_on_count >= 2);
  r.tick(100);  // 1000 ms
  TEST_ASSERT_EQUAL_STRING("AUX_DONE", r.last_type().c_str());
  TEST_ASSERT_EQUAL_STRING("a-2", r.last_event()->doc["command_id"].as<const char*>());
  TEST_ASSERT_FALSE(r.leds.aux);
  TEST_ASSERT_EQUAL(1000u, aux_pattern_duration_ms(contract::AuxPattern::Beacon));
}

// --- 7.7: telemetry and the shared sequence counter --------------------------------------------

void test_telemetry_once_per_second_shared_seq() {
  Rig r;
  r.core->set_battery_pct(87);
  r.core->net_tick();
  r.clock.now += 500;
  r.core->net_tick();
  r.route("r-1", "\"A1\",\"A2\"", ",\"flight_level_ft\":150");
  r.clock.now += 500;
  r.core->net_tick();
  TEST_ASSERT_EQUAL(2u, r.pub.sent.size());
  const Message& t = r.pub.sent[1];
  TEST_ASSERT_EQUAL_STRING("fleet/units/unit1/telemetry", t.topic.c_str());
  TEST_ASSERT_EQUAL(0, t.qos);
  TEST_ASSERT_EQUAL_STRING("MOVING", t.doc["status"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("A1_A2", t.doc["edge_id"].as<const char*>());
  TEST_ASSERT_EQUAL(87, t.doc["battery_pct"].as<int>());
  TEST_ASSERT_EQUAL(150, t.doc["flight_level_ft"].as<int>());
  // Disconnected: no telemetry and no sequence number used.
  r.core->set_connected(false);
  r.pub.connected = false;
  r.clock.now += 1000;
  r.core->net_tick();
  TEST_ASSERT_EQUAL(2u, r.pub.sent.size());
  assert_seq_consecutive(r);
}

int main(int, char**) {
  UNITY_BEGIN();
  RUN_TEST(test_route_executes_with_node_events);
  RUN_TEST(test_single_waypoint_route_completes_at_once);
  RUN_TEST(test_rejections);
  RUN_TEST(test_obstacle_fault_and_recover);
  RUN_TEST(test_tof_error_and_line_lost_fault);
  RUN_TEST(test_halt_idle_at_node);
  RUN_TEST(test_halt_moving_on_edge_then_recover_and_halt_again);
  RUN_TEST(test_mqtt_loss_hold_and_halt_in_hold);
  RUN_TEST(test_mqtt_loss_hold_then_route_continues_forward);
  RUN_TEST(test_mqtt_loss_hold_then_route_back_through_start);
  RUN_TEST(test_flight_level_rule);
  RUN_TEST(test_aux_pattern_and_aux_done);
  RUN_TEST(test_telemetry_once_per_second_shared_seq);
  return UNITY_END();
}
