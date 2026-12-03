// BONE-YARD message contract for the edge firmware (Requirements 2.1, 2.6).
//
// C++17, ArduinoJson 7, no Arduino or ESP-IDF dependency, so the same code runs on the ESP32
// and in the PlatformIO `native` test environment.
//
// Received payloads (unit commands, sector commands) go through the same pipeline as the
// Python Message_Codec (`skeleton-core/contracts/codec.py`):
//
//   1. size <= 4,096 bytes                                   -> Failure::Size
//   2. JSON object                                           -> Failure::Json
//   3. topic pattern and `{id}` / `{zone}` segment           -> Failure::Topic
//   4. `schema` equals the supported version                 -> Failure::Version
//   5. JSON Schema rules of `contracts/schemas/*.v1.json`    -> Failure::Schema
//   6. payload `unit_id` / `sector` equals the topic segment -> Failure::Topic
//
// Every failure names the failing field, or no field when none applies (size, JSON).
// Outgoing payloads (telemetry, events, sector alerts) are produced by builders that check
// their inputs against the same schema rules and never produce more than 4,096 bytes.
//
// The golden vectors in `skeleton-core/contracts/vectors/` are the shared test cases for this
// library and the Python codec.

#pragma once

#include <stddef.h>
#include <stdint.h>

namespace boneyard {
namespace contract {

// ---------------------------------------------------------------------------------------------
// Limits and schema identifiers

constexpr size_t kMaxPayloadBytes = 4096;   // Requirement 2.3
constexpr size_t kCommandIdMaxLen = 64;     // defs.v1.json CommandId
constexpr size_t kMaxWaypoints = 16;        // unit-cmd.v1.json Route.waypoints.maxItems
constexpr size_t kReportedEdgeIdMaxLen = 16;  // defs.v1.json ReportedEdgeId
constexpr uint16_t kMaxFlightLevelFt = 10000;  // defs.v1.json FlightLevel
constexpr size_t kMaxTopicLen = 40;         // longest topic: "fleet/units/unit1/telemetry"
constexpr size_t kFieldNameMaxLen = 32;     // longer unknown keys are truncated in Error::field

extern const char* const kTelemetrySchema;    // "boneyard/telemetry/v1"
extern const char* const kEventSchema;        // "boneyard/event/v1"
extern const char* const kUnitCmdSchema;      // "boneyard/unit-cmd/v1"
extern const char* const kSectorAlertSchema;  // "boneyard/sector-alert/v1"
extern const char* const kSectorCmdSchema;    // "boneyard/sector-cmd/v1"

// ---------------------------------------------------------------------------------------------
// Errors

enum class Failure : uint8_t { None, Size, Json, Topic, Version, Schema };

const char* failure_name(Failure f);  // "none", "size", "json", "topic", "version", "schema"

struct Error {
  Failure failure = Failure::None;
  // Failing payload field, empty when no field applies (size, json, unknown topic pattern).
  char field[kFieldNameMaxLen + 1] = {0};

  bool ok() const { return failure == Failure::None; }
  bool has_field() const { return field[0] != '\0'; }
};

// ---------------------------------------------------------------------------------------------
// Enumerations from defs.v1.json and the topic schemas

// Grid Node: column A-D, row 1-4 (D1). Value = column * 4 + (row - 1).
enum class Node : uint8_t {
  A1, A2, A3, A4, B1, B2, B3, B4, C1, C2, C3, C4, D1, D2, D3, D4
};
constexpr size_t kNodeCount = 16;

enum class UnitId : uint8_t { Unit1, Unit2 };
enum class UnitStatus : uint8_t { Idle, Moving, Faulted };  // DeviceUnitStatus
enum class UnitCmd : uint8_t { Route, Halt, Recover, AuxAction };
enum class EndAction : uint8_t { Hold, Land };
enum class AuxPattern : uint8_t { Beacon, Strobe, Sos };
enum class Sector : uint8_t { D2, A1, A4 };
enum class SectorCmd : uint8_t { Complete, PadState };
enum class PadState : uint8_t { Clear, Inbound, Occupied };
enum class AlertTrigger : uint8_t { Short, Long };
enum class FaultCause : uint8_t {
  TofObstacle, TofError, LineLost, SimObstacle, MavCollision, MavDistance
};
enum class RejectReason : uint8_t {
  Schema, NotAtStart, NotAdjacent, Busy, UnitFaulted, NotFaulted,
  UnsupportedPattern, NoFlightLevel, PositionLost, MavNack
};

const char* to_string(Node v);
const char* to_string(UnitId v);
const char* to_string(UnitStatus v);
const char* to_string(UnitCmd v);
const char* to_string(EndAction v);
const char* to_string(AuxPattern v);
const char* to_string(Sector v);
const char* to_string(SectorCmd v);
const char* to_string(PadState v);
const char* to_string(AlertTrigger v);
const char* to_string(FaultCause v);
const char* to_string(RejectReason v);

// Exact, case-sensitive lookups. Return false (and leave `out` unchanged) for unknown text.
bool parse_node(const char* text, Node& out);
bool parse_unit_id(const char* text, UnitId& out);

// Flight_Level: integer feet 0..10,000, or null (absent) for a ground Unit or landed UAV.
struct FlightLevel {
  bool present = false;
  uint16_t ft = 0;

  static FlightLevel none() { return FlightLevel{}; }
  static FlightLevel feet(uint16_t v) {
    FlightLevel f;
    f.present = true;
    f.ft = v;
    return f;
  }
  bool operator==(const FlightLevel& o) const {
    return present == o.present && (!present || ft == o.ft);
  }
  bool operator!=(const FlightLevel& o) const { return !(*this == o); }
};

// ---------------------------------------------------------------------------------------------
// Grid and identifier helpers

// True when the two Nodes share a Grid Edge (same column and adjacent rows, or same row and
// adjacent columns).
bool nodes_adjacent(Node a, Node b);

// Writes the Edge_ID of two adjacent Nodes ("B2_C2", lexicographic order) into `out`, which
// must hold at least 6 bytes. Returns false when the Nodes are not adjacent or `cap` is small.
bool format_edge_id(Node a, Node b, char* out, size_t cap);

bool is_edge_id(const char* text);           // one of the 24 Edge_IDs
bool is_edge_id_or_empty(const char* text);  // EdgeIdOrEmpty
bool is_reported_edge_id(const char* text);  // ReportedEdgeId: <= 16 chars of [A-Za-z0-9_]
bool is_command_id(const char* text);        // CommandId: 1..64 chars of [A-Za-z0-9-]

// ---------------------------------------------------------------------------------------------
// Topics (Requirement 2.1, 2.4)

enum class TopicKind : uint8_t { Telemetry, Event, UnitCmd, SectorAlert, SectorCmd };

struct TopicInfo {
  TopicKind kind = TopicKind::Telemetry;
  // Meaningful for the unit topic kinds (Telemetry, Event, UnitCmd).
  UnitId unit = UnitId::Unit1;
  // Meaningful for the sector topic kinds (SectorAlert, SectorCmd).
  Sector sector = Sector::D2;
};

// Matches one of the five topic patterns and checks the segment: `{id}` in {unit1, unit2};
// alert `{zone}` = D2; sector-command `{zone}` in {D2, A1, A4}. A bad segment fails with
// field `unit_id` or `sector`; a topic matching no pattern fails with no field.
Error parse_topic(const char* topic, TopicInfo& out);

// Topic writers. Return false when `cap` is too small or the combination is not allowed
// (alerts exist only for D2).
bool format_unit_topic(UnitId unit, TopicKind kind, char* out, size_t cap);
bool format_sector_topic(Sector sector, TopicKind kind, char* out, size_t cap);

// ---------------------------------------------------------------------------------------------
// Received messages: unit commands (unit-cmd.v1.json) and sector commands (sector-cmd.v1.json)

struct UnitCommand {
  UnitId unit_id = UnitId::Unit1;
  UnitCmd cmd = UnitCmd::Halt;
  char command_id[kCommandIdMaxLen + 1] = {0};
  // Set when `command_id` holds a schema-valid CommandId. On a failed parse this is the only
  // meaningful output: it lets the Unit answer CMD_REJECTED SCHEMA with the command id (7.2).
  bool has_command_id = false;

  // ROUTE only.
  Node waypoints[kMaxWaypoints] = {};
  uint8_t waypoint_count = 0;
  FlightLevel flight_level;             // absent or null -> ground Route
  EndAction end_action = EndAction::Hold;  // schema default

  // AUX_ACTION only.
  AuxPattern pattern = AuxPattern::Beacon;
};

struct SectorCommand {
  Sector sector = Sector::D2;
  SectorCmd cmd = SectorCmd::Complete;
  char command_id[kCommandIdMaxLen + 1] = {0};
  bool has_command_id = false;
  PadState state = PadState::Clear;  // PAD_STATE only
};

// Parse a payload received on `topic`. `length` is the payload size in bytes (MQTT payloads
// are not NUL-terminated). On failure `out` holds no command (see UnitCommand::has_command_id).
Error parse_unit_command(const char* topic, const char* payload, size_t length,
                         UnitCommand& out);
Error parse_sector_command(const char* topic, const char* payload, size_t length,
                           SectorCommand& out);

// ---------------------------------------------------------------------------------------------
// Outgoing messages: telemetry, events, sector alerts
//
// Every builder writes compact JSON (not NUL-counted in `length`, but NUL-terminated when it
// fits) into `out`, declares the schema version, and checks its inputs against the schema.
// Failure::Schema names the bad field; Failure::Size means the payload would exceed `cap - 1`
// bytes or 4,096 bytes. `seq` is the per-Unit counter shared by telemetry and events (7.7);
// `ts_ms` is device uptime in milliseconds.

struct Telemetry {
  UnitId unit_id = UnitId::Unit1;
  uint32_t seq = 0;
  uint64_t ts_ms = 0;
  Node node = Node::A1;
  const char* edge_id = "";  // Edge_ID, or "" when stopped at a Node
  UnitStatus status = UnitStatus::Idle;
  uint8_t battery_pct = 100;  // 0..100
  FlightLevel flight_level;
};

Error build_telemetry(const Telemetry& t, char* out, size_t cap, size_t& length);

// Fields common to every event except STATUS_OFFLINE.
struct EventHeader {
  UnitId unit_id = UnitId::Unit1;
  uint32_t seq = 0;
  uint64_t ts_ms = 0;
};

Error build_node_reached(const EventHeader& h, Node node, char* out, size_t cap,
                         size_t& length);
Error build_route_complete(const EventHeader& h, const char* command_id, Node node, char* out,
                           size_t cap, size_t& length);
// `edge_id` is a ReportedEdgeId: it may be "" or name an Edge outside the Grid (1.10).
Error build_fault_obstacle(const EventHeader& h, const char* edge_id, Node node,
                           FlightLevel flight_level, FaultCause cause, char* out, size_t cap,
                           size_t& length);
Error build_cmd_rejected(const EventHeader& h, const char* command_id, RejectReason reason,
                         char* out, size_t cap, size_t& length);
Error build_recovered(const EventHeader& h, Node node, char* out, size_t cap, size_t& length);
// `edge_id` is an Edge_ID, or "" when halted at a Node (7.14).
Error build_halted(const EventHeader& h, const char* command_id, Node node, const char* edge_id,
                   FlightLevel flight_level, char* out, size_t cap, size_t& length);
Error build_aux_done(const EventHeader& h, const char* command_id, char* out, size_t cap,
                     size_t& length);
Error build_position_lost(const EventHeader& h, char* out, size_t cap, size_t& length);
// Last Will (`lwt` true) or heartbeat loss (`lwt` false): `seq` and `ts_ms` are null (2.10).
Error build_status_offline(UnitId unit_id, bool lwt, char* out, size_t cap, size_t& length);

Error build_sector_alert(AlertTrigger trigger, uint64_t ts_ms, char* out, size_t cap,
                         size_t& length);

}  // namespace contract
}  // namespace boneyard
