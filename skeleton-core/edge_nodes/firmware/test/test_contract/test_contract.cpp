// Unity tests for lib/contract against the shared golden vectors and JSON Schemas in
// skeleton-core/contracts/ (Requirements 2.1, 2.6). Run with `pio test -e native`.

#include <ArduinoJson.h>
#include <unity.h>

#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include <functional>
#include <map>
#include <string>

#include "contract.h"

using namespace boneyard::contract;

namespace {

// --- locating and reading contracts/ -------------------------------------------------------------

std::string g_contracts_dir;  // ".../skeleton-core/contracts"

bool file_exists(const std::string& path) {
  FILE* f = fopen(path.c_str(), "rb");
  if (f == nullptr) return false;
  fclose(f);
  return true;
}

// BONEYARD_VECTORS_DIR, else derived from this file's path, else relative to the project dir.
std::string find_contracts_dir() {
  const char* env = getenv("BONEYARD_VECTORS_DIR");
  if (env != nullptr && env[0] != '\0') {
    std::string vectors(env);
    if (file_exists(vectors + "/unit-cmd/valid.json")) return vectors + "/..";
  }
  const std::string here(__FILE__);
  const std::string marker = "edge_nodes/firmware/";
  const size_t at = here.rfind(marker);
  if (at != std::string::npos) {
    const std::string dir = here.substr(0, at) + "contracts";
    if (file_exists(dir + "/vectors/unit-cmd/valid.json")) return dir;
  }
  for (const char* rel : {"../../contracts", "../../../contracts", "skeleton-core/contracts"}) {
    const std::string dir(rel);
    if (file_exists(dir + "/vectors/unit-cmd/valid.json")) return dir;
  }
  return "";
}

std::string read_file(const std::string& path) {
  std::string out;
  FILE* f = fopen(path.c_str(), "rb");
  if (f == nullptr) return out;
  char buf[4096];
  size_t n;
  while ((n = fread(buf, 1, sizeof buf, f)) > 0) out.append(buf, n);
  fclose(f);
  return out;
}

void load_json(const std::string& relative, JsonDocument& doc) {
  const std::string path = g_contracts_dir + "/" + relative;
  const std::string text = read_file(path);
  TEST_ASSERT_FALSE_MESSAGE(text.empty(), ("cannot read " + path).c_str());
  DeserializationError err = deserializeJson(doc, text);
  TEST_ASSERT_FALSE_MESSAGE(err, ("cannot parse " + path).c_str());
}

std::string payload_text(JsonObjectConst c) {
  if (!c["payload_raw"].isNull()) return std::string(c["payload_raw"].as<const char*>());
  std::string out;
  serializeJson(c["payload"], out);
  return out;
}

std::string case_label(const char* kind, JsonObjectConst c) {
  return std::string(kind) + "/" + c["name"].as<std::string>();
}

// --- schema enum helpers -------------------------------------------------------------------------

// Asserts that `to_string` over [0, n) yields exactly the schema's enum list, in order.
template <typename E>
void assert_enum_matches(JsonVariantConst schema_enum, size_t n, const char* what) {
  TEST_ASSERT_TRUE_MESSAGE(schema_enum.is<JsonArrayConst>(), what);
  JsonArrayConst values = schema_enum.as<JsonArrayConst>();
  TEST_ASSERT_EQUAL_UINT_MESSAGE(n, values.size(), what);
  size_t i = 0;
  for (JsonVariantConst v : values) {
    TEST_ASSERT_EQUAL_STRING_MESSAGE(v.as<const char*>(), to_string(static_cast<E>(i)), what);
    ++i;
  }
}

}  // namespace

void setUp() {}
void tearDown() {}

// --- enums and identifiers agree with the schema files -------------------------------------------

void test_enums_match_schema_files() {
  JsonDocument defs, event, unit_cmd, sector_cmd, alert;
  load_json("schemas/defs.v1.json", defs);
  load_json("schemas/event.v1.json", event);
  load_json("schemas/unit-cmd.v1.json", unit_cmd);
  load_json("schemas/sector-cmd.v1.json", sector_cmd);
  load_json("schemas/sector-alert.v1.json", alert);

  assert_enum_matches<Node>(defs["$defs"]["NodeName"]["enum"], kNodeCount, "NodeName");
  assert_enum_matches<UnitId>(defs["$defs"]["UnitId"]["enum"], 2, "UnitId");
  assert_enum_matches<UnitStatus>(defs["$defs"]["DeviceUnitStatus"]["enum"], 3,
                                  "DeviceUnitStatus");
  assert_enum_matches<UnitCmd>(unit_cmd["properties"]["cmd"]["enum"], 4, "unit cmd");
  assert_enum_matches<EndAction>(unit_cmd["$defs"]["Route"]["properties"]["end_action"]["enum"],
                                 2, "end_action");
  assert_enum_matches<AuxPattern>(unit_cmd["$defs"]["AuxAction"]["properties"]["pattern"]["enum"],
                                  3, "pattern");
  assert_enum_matches<Sector>(sector_cmd["properties"]["sector"]["enum"], 3, "sector");
  assert_enum_matches<SectorCmd>(sector_cmd["properties"]["cmd"]["enum"], 2, "sector cmd");
  assert_enum_matches<PadState>(sector_cmd["$defs"]["PadState"]["properties"]["state"]["enum"],
                                3, "pad state");
  assert_enum_matches<AlertTrigger>(alert["properties"]["trigger"]["enum"], 2, "trigger");
  assert_enum_matches<FaultCause>(
      event["$defs"]["FaultObstacle"]["properties"]["cause"]["enum"], 6, "cause");
  assert_enum_matches<RejectReason>(
      event["$defs"]["CmdRejected"]["properties"]["reason"]["enum"], 10, "reason");

  TEST_ASSERT_EQUAL_STRING(kTelemetrySchema, "boneyard/telemetry/v1");
  TEST_ASSERT_EQUAL_STRING(event["properties"]["schema"]["const"].as<const char*>(),
                           kEventSchema);
  TEST_ASSERT_EQUAL_STRING(unit_cmd["properties"]["schema"]["const"].as<const char*>(),
                           kUnitCmdSchema);
  TEST_ASSERT_EQUAL_STRING(sector_cmd["properties"]["schema"]["const"].as<const char*>(),
                           kSectorCmdSchema);
  TEST_ASSERT_EQUAL_STRING(alert["properties"]["schema"]["const"].as<const char*>(),
                           kSectorAlertSchema);

  // CommandId and limits.
  JsonVariantConst cid = defs["$defs"]["CommandId"];
  TEST_ASSERT_EQUAL_UINT(cid["maxLength"].as<unsigned>(), kCommandIdMaxLen);
  TEST_ASSERT_EQUAL_STRING("^[A-Za-z0-9-]+$", cid["pattern"].as<const char*>());
  TEST_ASSERT_EQUAL_UINT(defs["$defs"]["FlightLevel"]["maximum"].as<unsigned>(),
                         kMaxFlightLevelFt);
  TEST_ASSERT_EQUAL_UINT(defs["$defs"]["ReportedEdgeId"]["maxLength"].as<unsigned>(),
                         kReportedEdgeIdMaxLen);
  TEST_ASSERT_EQUAL_UINT(
      unit_cmd["$defs"]["Route"]["properties"]["waypoints"]["maxItems"].as<unsigned>(),
      kMaxWaypoints);
  TEST_ASSERT_EQUAL_UINT(4096, kMaxPayloadBytes);
}

void test_edge_ids_match_schema_enum() {
  JsonDocument defs;
  load_json("schemas/defs.v1.json", defs);
  JsonArrayConst edges = defs["$defs"]["EdgeId"]["enum"].as<JsonArrayConst>();
  TEST_ASSERT_EQUAL_UINT(24, edges.size());
  size_t formatted = 0;
  for (size_t a = 0; a < kNodeCount; ++a) {
    for (size_t b = 0; b < kNodeCount; ++b) {
      char id[8];
      if (!format_edge_id(static_cast<Node>(a), static_cast<Node>(b), id, sizeof id)) continue;
      ++formatted;
      bool listed = false;
      for (JsonVariantConst e : edges) listed = listed || strcmp(e.as<const char*>(), id) == 0;
      TEST_ASSERT_TRUE_MESSAGE(listed, id);
      TEST_ASSERT_TRUE_MESSAGE(is_edge_id(id), id);
    }
  }
  TEST_ASSERT_EQUAL_UINT(48, formatted);  // each of the 24 Edges from both ends
  for (JsonVariantConst e : edges) TEST_ASSERT_TRUE(is_edge_id(e.as<const char*>()));
  TEST_ASSERT_FALSE(is_edge_id("C2_B2"));  // not in lexicographic order
  TEST_ASSERT_FALSE(is_edge_id("A1_B2"));  // diagonal
  TEST_ASSERT_TRUE(is_edge_id_or_empty(""));
  TEST_ASSERT_TRUE(is_reported_edge_id("A1_B2"));
  TEST_ASSERT_FALSE(is_reported_edge_id("A1-B2"));
  TEST_ASSERT_FALSE(is_reported_edge_id("A1_B2_C3_D4_A1_B2"));  // 17 chars
}

void test_command_id_pattern() {
  TEST_ASSERT_TRUE(is_command_id("r7f3a91c2-000015"));
  TEST_ASSERT_TRUE(is_command_id(std::string(64, 'a').c_str()));
  TEST_ASSERT_FALSE(is_command_id(std::string(65, 'a').c_str()));
  TEST_ASSERT_FALSE(is_command_id(""));
  TEST_ASSERT_FALSE(is_command_id("c_1"));
  TEST_ASSERT_FALSE(is_command_id("c 1"));
  TEST_ASSERT_FALSE(is_command_id(nullptr));
}

// --- topics --------------------------------------------------------------------------------------

void test_topics() {
  TopicInfo info;
  TEST_ASSERT_TRUE(parse_topic("fleet/units/unit2/cmd", info).ok());
  TEST_ASSERT_TRUE(info.kind == TopicKind::UnitCmd && info.unit == UnitId::Unit2);
  TEST_ASSERT_TRUE(parse_topic("fleet/units/unit1/telemetry", info).ok());
  TEST_ASSERT_TRUE(info.kind == TopicKind::Telemetry);
  TEST_ASSERT_TRUE(parse_topic("fleet/sectors/A4/cmd", info).ok());
  TEST_ASSERT_TRUE(info.kind == TopicKind::SectorCmd && info.sector == Sector::A4);
  TEST_ASSERT_TRUE(parse_topic("fleet/sectors/D2/alert", info).ok());

  Error e = parse_topic("fleet/units/unit3/cmd", info);
  TEST_ASSERT_TRUE(e.failure == Failure::Topic);
  TEST_ASSERT_EQUAL_STRING("unit_id", e.field);
  e = parse_topic("fleet/sectors/A1/alert", info);
  TEST_ASSERT_TRUE(e.failure == Failure::Topic);
  TEST_ASSERT_EQUAL_STRING("sector", e.field);
  e = parse_topic("fleet/units/unit1/status", info);
  TEST_ASSERT_TRUE(e.failure == Failure::Topic && !e.has_field());
  e = parse_topic("fleet/units/unit1/cmd/extra", info);
  TEST_ASSERT_TRUE(e.failure == Failure::Topic && !e.has_field());

  char topic[kMaxTopicLen + 1];
  TEST_ASSERT_TRUE(format_unit_topic(UnitId::Unit1, TopicKind::Telemetry, topic, sizeof topic));
  TEST_ASSERT_EQUAL_STRING("fleet/units/unit1/telemetry", topic);
  TEST_ASSERT_TRUE(format_sector_topic(Sector::D2, TopicKind::SectorAlert, topic, sizeof topic));
  TEST_ASSERT_EQUAL_STRING("fleet/sectors/D2/alert", topic);
  TEST_ASSERT_FALSE(format_sector_topic(Sector::A1, TopicKind::SectorAlert, topic, sizeof topic));
  TEST_ASSERT_FALSE(format_unit_topic(UnitId::Unit1, TopicKind::Event, topic, 10));
}

// --- unit commands against the vectors -----------------------------------------------------------

void check_unit_command_fields(const UnitCommand& cmd, JsonObjectConst p, const char* label) {
  TEST_ASSERT_EQUAL_STRING_MESSAGE(p["unit_id"].as<const char*>(), to_string(cmd.unit_id), label);
  TEST_ASSERT_EQUAL_STRING_MESSAGE(p["command_id"].as<const char*>(), cmd.command_id, label);
  TEST_ASSERT_TRUE_MESSAGE(cmd.has_command_id, label);
  TEST_ASSERT_EQUAL_STRING_MESSAGE(p["cmd"].as<const char*>(), to_string(cmd.cmd), label);
  if (cmd.cmd == UnitCmd::Route) {
    JsonArrayConst wps = p["waypoints"].as<JsonArrayConst>();
    TEST_ASSERT_EQUAL_UINT_MESSAGE(wps.size(), cmd.waypoint_count, label);
    size_t i = 0;
    for (JsonVariantConst wp : wps) {
      TEST_ASSERT_EQUAL_STRING_MESSAGE(wp.as<const char*>(), to_string(cmd.waypoints[i++]), label);
    }
    if (p["flight_level_ft"].isNull()) {
      TEST_ASSERT_FALSE_MESSAGE(cmd.flight_level.present, label);
    } else {
      TEST_ASSERT_TRUE_MESSAGE(cmd.flight_level.present, label);
      TEST_ASSERT_EQUAL_UINT_MESSAGE(p["flight_level_ft"].as<unsigned>(), cmd.flight_level.ft,
                                     label);
    }
    const char* end_action = p["end_action"].isNull() ? "HOLD" : p["end_action"].as<const char*>();
    TEST_ASSERT_EQUAL_STRING_MESSAGE(end_action, to_string(cmd.end_action), label);
  }
  if (cmd.cmd == UnitCmd::AuxAction) {
    TEST_ASSERT_EQUAL_STRING_MESSAGE(p["pattern"].as<const char*>(), to_string(cmd.pattern),
                                     label);
  }
}

void test_unit_cmd_valid_vectors() {
  JsonDocument doc;
  load_json("vectors/unit-cmd/valid.json", doc);
  JsonArrayConst cases = doc["cases"].as<JsonArrayConst>();
  TEST_ASSERT_TRUE(cases.size() > 0);
  for (JsonObjectConst c : cases) {
    const std::string label = case_label("unit-cmd", c);
    const std::string text = payload_text(c);
    UnitCommand cmd;
    Error e = parse_unit_command(c["topic"].as<const char*>(), text.data(), text.size(), cmd);
    TEST_ASSERT_EQUAL_STRING_MESSAGE("none", failure_name(e.failure), label.c_str());
    check_unit_command_fields(cmd, c["payload"].as<JsonObjectConst>(), label.c_str());
  }
}

void test_unit_cmd_invalid_vectors() {
  JsonDocument doc;
  load_json("vectors/unit-cmd/invalid.json", doc);
  JsonArrayConst cases = doc["cases"].as<JsonArrayConst>();
  TEST_ASSERT_TRUE(cases.size() > 0);
  for (JsonObjectConst c : cases) {
    const std::string label = case_label("unit-cmd", c);
    const std::string text = payload_text(c);
    UnitCommand cmd;
    Error e = parse_unit_command(c["topic"].as<const char*>(), text.data(), text.size(), cmd);
    TEST_ASSERT_EQUAL_STRING_MESSAGE(c["failure"].as<const char*>(), failure_name(e.failure),
                                     label.c_str());
    const char* field = c["field"].isNull() ? "" : c["field"].as<const char*>();
    TEST_ASSERT_EQUAL_STRING_MESSAGE(field, e.field, label.c_str());
  }
}

// --- sector commands against the vectors ---------------------------------------------------------

void test_sector_cmd_valid_vectors() {
  JsonDocument doc;
  load_json("vectors/sector-cmd/valid.json", doc);
  JsonArrayConst cases = doc["cases"].as<JsonArrayConst>();
  TEST_ASSERT_TRUE(cases.size() > 0);
  for (JsonObjectConst c : cases) {
    const std::string label = case_label("sector-cmd", c);
    const std::string text = payload_text(c);
    SectorCommand cmd;
    Error e = parse_sector_command(c["topic"].as<const char*>(), text.data(), text.size(), cmd);
    TEST_ASSERT_EQUAL_STRING_MESSAGE("none", failure_name(e.failure), label.c_str());
    JsonObjectConst p = c["payload"].as<JsonObjectConst>();
    TEST_ASSERT_EQUAL_STRING_MESSAGE(p["sector"].as<const char*>(), to_string(cmd.sector),
                                     label.c_str());
    TEST_ASSERT_EQUAL_STRING_MESSAGE(p["command_id"].as<const char*>(), cmd.command_id,
                                     label.c_str());
    TEST_ASSERT_EQUAL_STRING_MESSAGE(p["cmd"].as<const char*>(), to_string(cmd.cmd),
                                     label.c_str());
    if (cmd.cmd == SectorCmd::PadState) {
      TEST_ASSERT_EQUAL_STRING_MESSAGE(p["state"].as<const char*>(), to_string(cmd.state),
                                       label.c_str());
    }
  }
}

void test_sector_cmd_invalid_vectors() {
  JsonDocument doc;
  load_json("vectors/sector-cmd/invalid.json", doc);
  JsonArrayConst cases = doc["cases"].as<JsonArrayConst>();
  TEST_ASSERT_TRUE(cases.size() > 0);
  for (JsonObjectConst c : cases) {
    const std::string label = case_label("sector-cmd", c);
    const std::string text = payload_text(c);
    SectorCommand cmd;
    Error e = parse_sector_command(c["topic"].as<const char*>(), text.data(), text.size(), cmd);
    TEST_ASSERT_EQUAL_STRING_MESSAGE(c["failure"].as<const char*>(), failure_name(e.failure),
                                     label.c_str());
    const char* field = c["field"].isNull() ? "" : c["field"].as<const char*>();
    TEST_ASSERT_EQUAL_STRING_MESSAGE(field, e.field, label.c_str());
  }
}

// --- parser edge cases ---------------------------------------------------------------------------

Failure parse_halt_text(const std::string& text, Error* out = nullptr) {
  UnitCommand cmd;
  Error e = parse_unit_command("fleet/units/unit1/cmd", text.data(), text.size(), cmd);
  if (out != nullptr) *out = e;
  return e.failure;
}

void test_payload_size_limit() {
  const std::string halt =
      "{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"c-1\","
      "\"cmd\":\"HALT\"}";
  std::string at_limit = halt;
  at_limit.insert(1, kMaxPayloadBytes - halt.size(), ' ');
  TEST_ASSERT_EQUAL_UINT(kMaxPayloadBytes, at_limit.size());
  TEST_ASSERT_TRUE(parse_halt_text(at_limit) == Failure::None);

  std::string over = halt;
  over.insert(1, kMaxPayloadBytes + 1 - halt.size(), ' ');
  Error e;
  TEST_ASSERT_TRUE(parse_halt_text(over, &e) == Failure::Size);
  TEST_ASSERT_FALSE(e.has_field());
}

void test_strict_json() {
  const std::string body =
      "\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"c-1\","
      "\"cmd\":\"HALT\"";
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + "}") == Failure::None);
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + "} x") == Failure::Json);        // trailing text
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",\"cmd\":\"HALT\"}") == Failure::Json);  // dup
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",cmd:\"HALT\"}") == Failure::Json);  // unquoted
  TEST_ASSERT_TRUE(parse_halt_text("{'schema':'boneyard/unit-cmd/v1'}") == Failure::Json);
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",\"x\":NaN}") == Failure::Json);
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",\"x\":\"\xC3\x28\"}") == Failure::Json);  // UTF-8
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",\"x\":\"a\tb\"}") == Failure::Json);  // control
  TEST_ASSERT_TRUE(parse_halt_text("\"HALT\"") == Failure::Json);  // not an object
  TEST_ASSERT_TRUE(parse_halt_text("") == Failure::Json);
  // Well-formed UTF-8 in an undeclared key is a schema failure naming that key.
  Error e;
  TEST_ASSERT_TRUE(parse_halt_text("{" + body + ",\"z\xC3\xA9\":1}", &e) == Failure::Schema);
  TEST_ASSERT_EQUAL_STRING("z\xC3\xA9", e.field);
}

void test_schema_failure_keeps_command_id() {
  const std::string text =
      "{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"r1-000007\","
      "\"cmd\":\"ROUTE\",\"waypoints\":[\"A1\",\"Z9\"]}";
  UnitCommand cmd;
  Error e = parse_unit_command("fleet/units/unit1/cmd", text.data(), text.size(), cmd);
  TEST_ASSERT_TRUE(e.failure == Failure::Schema);
  TEST_ASSERT_EQUAL_STRING("waypoints", e.field);
  TEST_ASSERT_TRUE(cmd.has_command_id);
  TEST_ASSERT_EQUAL_STRING("r1-000007", cmd.command_id);
}

void test_flight_level_integer_rules() {
  const std::string head =
      "{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit1\",\"command_id\":\"c-1\","
      "\"cmd\":\"ROUTE\",\"waypoints\":[\"A1\"],\"flight_level_ft\":";
  UnitCommand cmd;
  std::string t = head + "300.0}";
  TEST_ASSERT_TRUE(parse_unit_command("fleet/units/unit1/cmd", t.data(), t.size(), cmd).ok());
  TEST_ASSERT_TRUE(cmd.flight_level == FlightLevel::feet(300));
  for (const char* bad : {"10001", "150.5", "true", "\"150\""}) {
    t = head + bad + "}";
    Error e = parse_unit_command("fleet/units/unit1/cmd", t.data(), t.size(), cmd);
    TEST_ASSERT_TRUE_MESSAGE(e.failure == Failure::Schema, bad);
    TEST_ASSERT_EQUAL_STRING_MESSAGE("flight_level_ft", e.field, bad);
  }
  t = head + "10000}";
  TEST_ASSERT_TRUE(parse_unit_command("fleet/units/unit1/cmd", t.data(), t.size(), cmd).ok());
}

// --- builders against the vectors ----------------------------------------------------------------

using Builder = std::function<Error(char*, size_t, size_t&)>;

EventHeader hdr(UnitId u, uint32_t seq, uint64_t ts) {
  EventHeader h;
  h.unit_id = u;
  h.seq = seq;
  h.ts_ms = ts;
  return h;
}

Telemetry telemetry(UnitId u, uint32_t seq, uint64_t ts, Node node, const char* edge,
                    UnitStatus status, uint8_t battery, FlightLevel fl) {
  Telemetry t;
  t.unit_id = u;
  t.seq = seq;
  t.ts_ms = ts;
  t.node = node;
  t.edge_id = edge;
  t.status = status;
  t.battery_pct = battery;
  t.flight_level = fl;
  return t;
}

// One builder call per valid vector case, keyed "<kind>/<case name>".
std::map<std::string, Builder> builder_cases() {
  using U = UnitId;
  const FlightLevel none = FlightLevel::none();
  std::map<std::string, Builder> m;
  m["telemetry/moving_on_edge_fl150"] = [=](char* o, size_t c, size_t& n) {
    return build_telemetry(telemetry(U::Unit1, 42, 183020, Node::B2, "B2_C2", UnitStatus::Moving,
                                     87, FlightLevel::feet(150)),
                           o, c, n);
  };
  m["telemetry/idle_at_home_ground"] = [=](char* o, size_t c, size_t& n) {
    return build_telemetry(
        telemetry(U::Unit2, 0, 0, Node::A4, "", UnitStatus::Idle, 100, none), o, c, n);
  };
  m["telemetry/faulted_battery_zero_max_fl"] = [=](char* o, size_t c, size_t& n) {
    return build_telemetry(telemetry(U::Unit1, 9001, 5000000, Node::D4, "D3_D4",
                                     UnitStatus::Faulted, 0, FlightLevel::feet(10000)),
                           o, c, n);
  };
  m["telemetry/idle_fl_zero"] = [=](char* o, size_t c, size_t& n) {
    return build_telemetry(
        telemetry(U::Unit2, 7, 7000, Node::D2, "", UnitStatus::Idle, 35, FlightLevel::feet(0)), o,
        c, n);
  };
  m["event/node_reached_a2"] = [=](char* o, size_t c, size_t& n) {
    return build_node_reached(hdr(U::Unit1, 43, 184000), Node::A2, o, c, n);
  };
  m["event/route_complete_d2"] = [=](char* o, size_t c, size_t& n) {
    return build_route_complete(hdr(U::Unit2, 88, 240100), "r7f3a91c2-000014", Node::D2, o, c, n);
  };
  m["event/fault_obstacle_b2_c2"] = [=](char* o, size_t c, size_t& n) {
    return build_fault_obstacle(hdr(U::Unit1, 57, 191440), "B2_C2", Node::B2,
                                FlightLevel::feet(150), FaultCause::TofObstacle, o, c, n);
  };
  m["event/fault_obstacle_empty_edge"] = [=](char* o, size_t c, size_t& n) {
    return build_fault_obstacle(hdr(U::Unit2, 3, 3000), "", Node::A4, none, FaultCause::TofError,
                                o, c, n);
  };
  m["event/fault_obstacle_undefined_edge"] = [=](char* o, size_t c, size_t& n) {
    return build_fault_obstacle(hdr(U::Unit1, 4, 4000), "A1_B2", Node::A1, none,
                                FaultCause::LineLost, o, c, n);
  };
  m["event/cmd_rejected_busy"] = [=](char* o, size_t c, size_t& n) {
    return build_cmd_rejected(hdr(U::Unit2, 12, 5100), "r7f3a91c2-000009", RejectReason::Busy, o,
                              c, n);
  };
  m["event/cmd_rejected_unit_faulted"] = [=](char* o, size_t c, size_t& n) {
    return build_cmd_rejected(hdr(U::Unit2, 32, 97100), "r7f3a91c2-000044",
                              RejectReason::UnitFaulted, o, c, n);
  };
  m["event/recovered_c2"] = [=](char* o, size_t c, size_t& n) {
    return build_recovered(hdr(U::Unit1, 70, 260000), Node::C2, o, c, n);
  };
  m["event/halted_on_edge"] = [=](char* o, size_t c, size_t& n) {
    return build_halted(hdr(U::Unit2, 31, 96020), "r7f3a91c2-000040", Node::B3, "B3_C3",
                        FlightLevel::feet(300), o, c, n);
  };
  m["event/halted_at_node"] = [=](char* o, size_t c, size_t& n) {
    return build_halted(hdr(U::Unit1, 64, 201310), "r7f3a91c2-000041", Node::A2, "", none, o, c,
                        n);
  };
  m["event/aux_done"] = [=](char* o, size_t c, size_t& n) {
    return build_aux_done(hdr(U::Unit1, 5, 6000), "r7f3a91c2-000002", o, c, n);
  };
  m["event/position_lost"] = [=](char* o, size_t c, size_t& n) {
    return build_position_lost(hdr(U::Unit2, 14, 14000), o, c, n);
  };
  m["event/status_offline_last_will"] = [=](char* o, size_t c, size_t& n) {
    return build_status_offline(U::Unit1, true, o, c, n);
  };
  m["event/status_offline_heartbeat_loss"] = [=](char* o, size_t c, size_t& n) {
    return build_status_offline(U::Unit2, false, o, c, n);
  };
  m["sector-alert/long_press"] = [=](char* o, size_t c, size_t& n) {
    return build_sector_alert(AlertTrigger::Long, 71234, o, c, n);
  };
  m["sector-alert/short_press"] = [=](char* o, size_t c, size_t& n) {
    return build_sector_alert(AlertTrigger::Short, 0, o, c, n);
  };
  return m;
}

void check_builders_for(const char* kind, const std::map<std::string, Builder>& builders,
                        size_t& covered) {
  JsonDocument doc;
  load_json(std::string("vectors/") + kind + "/valid.json", doc);
  for (JsonObjectConst c : doc["cases"].as<JsonArrayConst>()) {
    const std::string label = case_label(kind, c);
    auto it = builders.find(label);
    TEST_ASSERT_TRUE_MESSAGE(it != builders.end(), ("no builder case for " + label).c_str());
    char out[kMaxPayloadBytes + 1];
    size_t n = 0;
    Error e = it->second(out, sizeof out, n);
    TEST_ASSERT_EQUAL_STRING_MESSAGE("none", failure_name(e.failure), label.c_str());
    TEST_ASSERT_EQUAL_UINT_MESSAGE(strlen(out), n, label.c_str());

    JsonDocument built;
    TEST_ASSERT_FALSE_MESSAGE(deserializeJson(built, out, n), label.c_str());
    const bool equal = built.as<JsonVariantConst>() == c["payload"];
    std::string got(out, n);
    TEST_ASSERT_TRUE_MESSAGE(equal, (label + " built " + got).c_str());

    // The vector's topic is the one the firmware would publish this payload on.
    TopicInfo info;
    TEST_ASSERT_TRUE_MESSAGE(parse_topic(c["topic"].as<const char*>(), info).ok(), label.c_str());
    char topic[kMaxTopicLen + 1];
    if (info.kind == TopicKind::SectorAlert) {
      TEST_ASSERT_TRUE(format_sector_topic(info.sector, info.kind, topic, sizeof topic));
    } else {
      UnitId unit;
      TEST_ASSERT_TRUE(parse_unit_id(built["unit_id"].as<const char*>(), unit));
      TEST_ASSERT_TRUE(format_unit_topic(unit, info.kind, topic, sizeof topic));
    }
    TEST_ASSERT_EQUAL_STRING_MESSAGE(c["topic"].as<const char*>(), topic, label.c_str());
    ++covered;
  }
}

void test_builders_reproduce_valid_vectors() {
  const auto builders = builder_cases();
  size_t covered = 0;
  check_builders_for("telemetry", builders, covered);
  check_builders_for("event", builders, covered);
  check_builders_for("sector-alert", builders, covered);
  TEST_ASSERT_EQUAL_UINT(builders.size(), covered);  // no stale builder cases
}

void test_builders_reject_schema_violations() {
  char out[512];
  size_t n = 99;
  const EventHeader h = hdr(UnitId::Unit1, 1, 1);

  Error e = build_route_complete(h, "bad id", Node::D2, out, sizeof out, n);
  TEST_ASSERT_TRUE(e.failure == Failure::Schema);
  TEST_ASSERT_EQUAL_STRING("command_id", e.field);
  TEST_ASSERT_EQUAL_UINT(0, n);

  e = build_halted(h, "c-1", Node::B2, "A1_B2", FlightLevel::none(), out, sizeof out, n);
  TEST_ASSERT_EQUAL_STRING("edge_id", e.field);  // HALTED needs a Grid Edge_ID or ""

  e = build_fault_obstacle(h, "A1-B2", Node::A1, FlightLevel::none(), FaultCause::LineLost, out,
                           sizeof out, n);
  TEST_ASSERT_EQUAL_STRING("edge_id", e.field);

  Telemetry t = telemetry(UnitId::Unit1, 1, 1, Node::A1, "", UnitStatus::Idle, 101,
                          FlightLevel::none());
  e = build_telemetry(t, out, sizeof out, n);
  TEST_ASSERT_EQUAL_STRING("battery_pct", e.field);
  t.battery_pct = 50;
  t.flight_level = FlightLevel::feet(10001);
  e = build_telemetry(t, out, sizeof out, n);
  TEST_ASSERT_EQUAL_STRING("flight_level_ft", e.field);

  e = build_cmd_rejected(h, "c-1", RejectReason::Schema, out, 20, n);  // buffer too small
  TEST_ASSERT_TRUE(e.failure == Failure::Size);
  TEST_ASSERT_EQUAL_UINT(0, n);
}

// A builder's output parses back through the strict scan used for received payloads, and the
// SCHEMA reject reason round-trips for a salvaged command id.
void test_cmd_rejected_for_salvaged_id() {
  const std::string text =
      "{\"schema\":\"boneyard/unit-cmd/v1\",\"unit_id\":\"unit2\",\"command_id\":\"r1-9\","
      "\"cmd\":\"AUX_ACTION\",\"pattern\":\"DISCO\"}";
  UnitCommand cmd;
  Error e = parse_unit_command("fleet/units/unit2/cmd", text.data(), text.size(), cmd);
  TEST_ASSERT_EQUAL_STRING("pattern", e.field);
  char out[256];
  size_t n;
  TEST_ASSERT_TRUE(build_cmd_rejected(hdr(UnitId::Unit2, 5, 10), cmd.command_id,
                                      RejectReason::Schema, out, sizeof out, n)
                       .ok());
  JsonDocument d;
  TEST_ASSERT_FALSE(deserializeJson(d, out, n));
  TEST_ASSERT_EQUAL_STRING("r1-9", d["command_id"].as<const char*>());
  TEST_ASSERT_EQUAL_STRING("SCHEMA", d["reason"].as<const char*>());
}

int run_all() {
  UNITY_BEGIN();
  RUN_TEST(test_enums_match_schema_files);
  RUN_TEST(test_edge_ids_match_schema_enum);
  RUN_TEST(test_command_id_pattern);
  RUN_TEST(test_topics);
  RUN_TEST(test_unit_cmd_valid_vectors);
  RUN_TEST(test_unit_cmd_invalid_vectors);
  RUN_TEST(test_sector_cmd_valid_vectors);
  RUN_TEST(test_sector_cmd_invalid_vectors);
  RUN_TEST(test_payload_size_limit);
  RUN_TEST(test_strict_json);
  RUN_TEST(test_schema_failure_keeps_command_id);
  RUN_TEST(test_flight_level_integer_rules);
  RUN_TEST(test_builders_reproduce_valid_vectors);
  RUN_TEST(test_builders_reject_schema_violations);
  RUN_TEST(test_cmd_rejected_for_salvaged_id);
  return UNITY_END();
}

int main(int, char**) {
  g_contracts_dir = find_contracts_dir();
  if (g_contracts_dir.empty()) {
    fprintf(stderr,
            "contracts/vectors not found; set BONEYARD_VECTORS_DIR to "
            "skeleton-core/contracts/vectors\n");
    return 1;
  }
  return run_all();
}
