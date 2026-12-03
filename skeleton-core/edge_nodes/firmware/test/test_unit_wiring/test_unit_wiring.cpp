// Unity tests for lib/unit_wiring: the outbox between unit_core and esp-mqtt, provisioning
// validation and the serial console parser, and sensor conversions (task 14.3; Requirements
// 7.4, 7.7). Run with `pio test -e native`.
#include <unity.h>
#include <string.h>

#include <map>
#include <string>

#include "outbox.h"
#include "provisioning.h"
#include "sensors.h"

using namespace boneyard;
using namespace boneyard::unit;

namespace {

struct FakeClock : IClock {
  uint64_t now = 1000;
  uint64_t now_ms() override { return now; }
};

struct MapStore : IKeyValueStore {
  std::map<std::string, std::string> kv;
  bool get(const char* key, char* out, size_t cap) override {
    auto it = kv.find(key);
    if (it == kv.end() || it->second.size() + 1 > cap) return false;
    memcpy(out, it->second.c_str(), it->second.size() + 1);
    return true;
  }
  bool put(const char* key, const char* value) override {
    kv[key] = value;
    return true;
  }
  bool erase_all() override {
    kv.clear();
    return true;
  }
};

const char* kEvt = "fleet/units/unit1/event";
const char* kTel = "fleet/units/unit1/telemetry";

bool pub(Outbox& o, const char* topic, const char* body, uint8_t qos) {
  return o.publish(topic, body, strlen(body), qos);
}

// Hands every pending message to a fake client that returns msg ids from `next_id`, and
// returns the payloads in hand-off order joined by ','.
std::string drain(Outbox& o, int& next_id) {
  std::string out;
  OutboxMessage m;
  while (o.peek_pending(m)) {
    if (!out.empty()) out += ",";
    out += std::string(m.payload, m.length);
    o.mark_sent(m.token, m.qos == 0 ? 0 : next_id++);
  }
  return out;
}

MapStore provisioned_store() {
  MapStore s;
  s.kv = {{"unit_id", "unit2"},      {"home_node", "A4"},
          {"wifi_ssid", "Lab Net"},  {"wifi_pass", "password123"},
          {"mqtt_uri", "mqtt://192.168.1.10:1883"}, {"mqtt_pass", "s3cret"}};
  return s;
}

}  // namespace

void setUp() {}
void tearDown() {}

// --- outbox ---------------------------------------------------------------------------------------

void test_outbox_refuses_qos0_while_disconnected_and_holds_qos1() {
  FakeClock clock;
  Outbox o(clock);
  int id = 1;
  TEST_ASSERT_FALSE(pub(o, kTel, "t0", 0));
  TEST_ASSERT_TRUE(pub(o, kEvt, "e1", 1));  // FAULT_OBSTACLE while down is held (7.4)
  TEST_ASSERT_TRUE(pub(o, kEvt, "e2", 1));
  TEST_ASSERT_EQUAL_STRING("", drain(o, id).c_str());  // nothing handed off while down
  TEST_ASSERT_EQUAL_UINT32(2, o.size());
  o.set_connected(true);
  TEST_ASSERT_TRUE(pub(o, kTel, "t3", 0));
  // Held events leave first, then the newer telemetry: sequence order kept (7.7).
  TEST_ASSERT_EQUAL_STRING("e1,e2,t3", drain(o, id).c_str());
  TEST_ASSERT_EQUAL_UINT32(2, o.size());  // e1, e2 in flight until PUBACK
  o.on_acked(1);
  o.on_acked(2);
  TEST_ASSERT_EQUAL_UINT32(0, o.size());
}

void test_outbox_link_drop_resends_unacked_and_drops_queued_telemetry() {
  FakeClock clock;
  Outbox o(clock);
  int id = 10;
  o.set_connected(true);
  pub(o, kEvt, "e1", 1);
  pub(o, kEvt, "e2", 1);
  TEST_ASSERT_EQUAL_STRING("e1,e2", drain(o, id).c_str());
  o.on_acked(10);  // e1 acknowledged, e2 not
  pub(o, kTel, "t3", 0);
  o.set_connected(false);
  TEST_ASSERT_EQUAL_UINT32(1, o.size());  // t3 discarded, e2 back to pending
  TEST_ASSERT_EQUAL_UINT32(1, o.dropped());
  o.set_connected(true);
  TEST_ASSERT_EQUAL_STRING("e2", drain(o, id).c_str());
}

void test_outbox_early_puback_releases_on_mark_sent() {
  FakeClock clock;
  Outbox o(clock);
  o.set_connected(true);
  pub(o, kEvt, "e1", 1);
  OutboxMessage m;
  TEST_ASSERT_TRUE(o.peek_pending(m));
  o.on_acked(7);  // PUBACK processed before the net task records the msg id
  o.mark_sent(m.token, 7);
  TEST_ASSERT_EQUAL_UINT32(0, o.size());
}

void test_outbox_expires_after_ten_minutes() {
  FakeClock clock;
  Outbox o(clock);
  pub(o, kEvt, "e1", 1);
  clock.now += kOutboxExpiryMs;
  TEST_ASSERT_EQUAL_UINT32(0, o.expire());  // exactly 10 min: still held
  clock.now += 1;
  TEST_ASSERT_EQUAL_UINT32(1, o.expire());
  TEST_ASSERT_EQUAL_UINT32(0, o.size());
}

void test_outbox_full_and_oversize_are_refused() {
  FakeClock clock;
  Outbox o(clock);
  for (size_t i = 0; i < kOutboxSlots; ++i) TEST_ASSERT_TRUE(pub(o, kEvt, "e", 1));
  TEST_ASSERT_FALSE(pub(o, kEvt, "e", 1));
  Outbox o2(clock);
  static char big[kOutboxPayloadMax + 2];
  memset(big, 'x', sizeof big - 1);
  big[sizeof big - 1] = '\0';
  TEST_ASSERT_FALSE(o2.publish(kEvt, big, kOutboxPayloadMax + 1, 1));
  TEST_ASSERT_TRUE(o2.publish(kEvt, big, kOutboxPayloadMax, 1));
  TEST_ASSERT_FALSE(o2.publish(kEvt, "x", 1, 2));  // QoS 2 is not used by the contract
}

// --- provisioning ---------------------------------------------------------------------------------

void test_provisioning_loads_valid_store() {
  MapStore s = provisioned_store();
  Provisioning p;
  const ProvisioningResult r = load_provisioning(s, p);
  TEST_ASSERT_TRUE(r.ok);
  TEST_ASSERT_TRUE(p.unit_id == contract::UnitId::Unit2);
  TEST_ASSERT_TRUE(p.home_node == contract::Node::A4);
  TEST_ASSERT_TRUE(p.home_heading == Heading::North);  // optional key absent
  TEST_ASSERT_EQUAL_STRING("Lab Net", p.wifi_ssid);
  TEST_ASSERT_EQUAL_STRING("mqtt://192.168.1.10:1883", p.mqtt_uri);
}

void test_provisioning_names_missing_or_invalid_key() {
  MapStore empty;
  Provisioning p;
  ProvisioningResult r = load_provisioning(empty, p);
  TEST_ASSERT_FALSE(r.ok);
  TEST_ASSERT_TRUE(r.missing);
  TEST_ASSERT_EQUAL_STRING("unit_id", r.key);

  MapStore s = provisioned_store();
  s.kv["home_node"] = "E5";
  r = load_provisioning(s, p);
  TEST_ASSERT_FALSE(r.ok);
  TEST_ASSERT_FALSE(r.missing);
  TEST_ASSERT_EQUAL_STRING("home_node", r.key);
}

void test_validate_setting_rules() {
  TEST_ASSERT_TRUE(validate_setting("unit_id", "unit1"));
  TEST_ASSERT_FALSE(validate_setting("unit_id", "unit3"));
  TEST_ASSERT_TRUE(validate_setting("home_head", "E"));
  TEST_ASSERT_FALSE(validate_setting("home_head", "east"));
  TEST_ASSERT_FALSE(validate_setting("wifi_pass", "short"));
  TEST_ASSERT_TRUE(validate_setting("mqtt_uri", "mqtt://broker.lan"));
  TEST_ASSERT_FALSE(validate_setting("mqtt_uri", "mqtts://broker.lan"));
  TEST_ASSERT_FALSE(validate_setting("mqtt_uri", "mqtt://host:70000"));
  TEST_ASSERT_FALSE(validate_setting("mqtt_uri", "mqtt://host/path"));
  TEST_ASSERT_FALSE(validate_setting("mqtt_user", "unit1"));  // username is the Unit ID
  TEST_ASSERT_TRUE(is_secret_key("wifi_pass"));
  TEST_ASSERT_TRUE(is_secret_key("mqtt_pass"));
  TEST_ASSERT_FALSE(is_secret_key("wifi_ssid"));
}

void test_console_parser() {
  char l1[] = "  set wifi_ssid  Lab Net 2  \r";
  ConsoleCommand c = parse_console_line(l1);
  TEST_ASSERT_TRUE(c.verb == ConsoleVerb::Set);
  TEST_ASSERT_EQUAL_STRING("wifi_ssid", c.key);
  TEST_ASSERT_EQUAL_STRING("Lab Net 2", c.value);
  char l2[] = "set mqtt_pass";
  c = parse_console_line(l2);
  TEST_ASSERT_TRUE(c.verb == ConsoleVerb::Set);
  TEST_ASSERT_NULL(c.value);
  char l3[] = "show";
  TEST_ASSERT_TRUE(parse_console_line(l3).verb == ConsoleVerb::Show);
  char l4[] = "show me";
  TEST_ASSERT_TRUE(parse_console_line(l4).verb == ConsoleVerb::Unknown);
  char l5[] = "   ";
  TEST_ASSERT_TRUE(parse_console_line(l5).verb == ConsoleVerb::Empty);
}

// --- sensors --------------------------------------------------------------------------------------

void test_line_sample_from_levels() {
  const bool none[5] = {false, false, false, false, false};
  TEST_ASSERT_FALSE(line_sample_from(none, 5, 4).detected);
  const bool centre[5] = {false, false, true, false, false};
  LineSample s = line_sample_from(centre, 5, 4);
  TEST_ASSERT_TRUE(s.detected);
  TEST_ASSERT_FALSE(s.intersection);
  TEST_ASSERT_EQUAL_INT8(0, s.offset);
  const bool right[5] = {false, false, false, true, true};
  TEST_ASSERT_EQUAL_INT8(75, line_sample_from(right, 5, 4).offset);
  const bool cross[5] = {true, true, true, true, false};
  TEST_ASSERT_TRUE(line_sample_from(cross, 5, default_intersection_min(5)).intersection);
  TEST_ASSERT_EQUAL_UINT32(3, default_intersection_min(3));
}

void test_battery_pct_from_mv() {
  TEST_ASSERT_EQUAL_UINT8(0, battery_pct_from_mv(6000, 6600, 8400));
  TEST_ASSERT_EQUAL_UINT8(50, battery_pct_from_mv(7500, 6600, 8400));
  TEST_ASSERT_EQUAL_UINT8(100, battery_pct_from_mv(9000, 6600, 8400));
}

int main(int, char**) {
  UNITY_BEGIN();
  RUN_TEST(test_outbox_refuses_qos0_while_disconnected_and_holds_qos1);
  RUN_TEST(test_outbox_link_drop_resends_unacked_and_drops_queued_telemetry);
  RUN_TEST(test_outbox_early_puback_releases_on_mark_sent);
  RUN_TEST(test_outbox_expires_after_ten_minutes);
  RUN_TEST(test_outbox_full_and_oversize_are_refused);
  RUN_TEST(test_provisioning_loads_valid_store);
  RUN_TEST(test_provisioning_names_missing_or_invalid_key);
  RUN_TEST(test_validate_setting_rules);
  RUN_TEST(test_console_parser);
  RUN_TEST(test_line_sample_from_levels);
  RUN_TEST(test_battery_pct_from_mv);
  return UNITY_END();
}
