// BONE-YARD firmware contract library. See contract.h for the pipeline and the API.

#include "contract.h"

#include <ArduinoJson.h>

#include <math.h>
#include <stdio.h>
#include <string.h>

namespace boneyard {
namespace contract {

const char* const kTelemetrySchema = "boneyard/telemetry/v1";
const char* const kEventSchema = "boneyard/event/v1";
const char* const kUnitCmdSchema = "boneyard/unit-cmd/v1";
const char* const kSectorAlertSchema = "boneyard/sector-alert/v1";
const char* const kSectorCmdSchema = "boneyard/sector-cmd/v1";

namespace {

// Nesting limit shared by the strict syntax scan and ArduinoJson. No valid payload nests deeper
// than 2 (object -> waypoints array). A deeper payload is reported as a JSON failure.
constexpr uint8_t kNestingLimit = 32;

// --- enum tables -------------------------------------------------------------------------------

const char* const kNodeNames[kNodeCount] = {"A1", "A2", "A3", "A4", "B1", "B2", "B3", "B4",
                                            "C1", "C2", "C3", "C4", "D1", "D2", "D3", "D4"};
const char* const kUnitIdNames[] = {"unit1", "unit2"};
const char* const kUnitStatusNames[] = {"IDLE", "MOVING", "FAULTED"};
const char* const kUnitCmdNames[] = {"ROUTE", "HALT", "RECOVER", "AUX_ACTION"};
const char* const kEndActionNames[] = {"HOLD", "LAND"};
const char* const kAuxPatternNames[] = {"BEACON", "STROBE", "SOS"};
const char* const kSectorNames[] = {"D2", "A1", "A4"};
const char* const kSectorCmdNames[] = {"COMPLETE", "PAD_STATE"};
const char* const kPadStateNames[] = {"CLEAR", "INBOUND", "OCCUPIED"};
const char* const kAlertTriggerNames[] = {"SHORT", "LONG"};
const char* const kFaultCauseNames[] = {"TOF_OBSTACLE", "TOF_ERROR",     "LINE_LOST",
                                        "SIM_OBSTACLE", "MAV_COLLISION", "MAV_DISTANCE"};
const char* const kRejectReasonNames[] = {"SCHEMA",      "NOT_AT_START",        "NOT_ADJACENT",
                                          "BUSY",        "UNIT_FAULTED",        "NOT_FAULTED",
                                          "UNSUPPORTED_PATTERN", "NO_FLIGHT_LEVEL",
                                          "POSITION_LOST", "MAV_NACK"};

// Exact match of a (length-delimited) JSON string against a NUL-terminated literal. Strings in
// a JsonDocument may contain "\u0000", so the length is compared too.
bool str_eq(JsonString s, const char* lit) {
  const size_t n = strlen(lit);
  return s.size() == n && memcmp(s.c_str(), lit, n) == 0;
}

template <size_t N>
bool lookup(JsonString s, const char* const (&names)[N], size_t& index) {
  for (size_t i = 0; i < N; ++i) {
    if (str_eq(s, names[i])) {
      index = i;
      return true;
    }
  }
  return false;
}

template <size_t N>
bool lookup_cstr(const char* s, const char* const (&names)[N], size_t& index) {
  if (s == nullptr) return false;
  for (size_t i = 0; i < N; ++i) {
    if (strcmp(s, names[i]) == 0) {
      index = i;
      return true;
    }
  }
  return false;
}

template <typename E, size_t N>
const char* name_of(E v, const char* const (&names)[N]) {
  const size_t i = static_cast<size_t>(v);
  return i < N ? names[i] : "";
}

// --- errors ------------------------------------------------------------------------------------

Error make_error(Failure f, const char* field = nullptr, size_t len = 0) {
  Error e;
  e.failure = f;
  if (field != nullptr) {
    if (len == 0) len = strlen(field);
    if (len > kFieldNameMaxLen) len = kFieldNameMaxLen;
    memcpy(e.field, field, len);
    e.field[len] = '\0';
  }
  return e;
}

Error schema_error(const char* field) { return make_error(Failure::Schema, field); }

// --- strict JSON syntax scan ---------------------------------------------------------------------
//
// ArduinoJson is lenient: it accepts single-quoted strings and unquoted keys, ignores trailing
// text after the root value, does not check UTF-8, and keeps only the last of duplicate keys.
// The Python codec rejects all of these as `json` failures, so this RFC 8259 scan runs first.
// It also counts object members so duplicate keys can be detected after ArduinoJson merges them.

class StrictJsonScanner {
 public:
  StrictJsonScanner(const char* data, size_t len)
      : p_(reinterpret_cast<const uint8_t*>(data)),
        end_(reinterpret_cast<const uint8_t*>(data) + len) {}

  bool scan() {
    skip_ws();
    if (!value(0)) return false;
    skip_ws();
    return p_ == end_;
  }

  uint32_t object_members() const { return members_; }

 private:
  const uint8_t* p_;
  const uint8_t* end_;
  uint32_t members_ = 0;

  bool at_end() const { return p_ >= end_; }
  uint8_t peek() const { return at_end() ? 0 : *p_; }

  void skip_ws() {
    while (!at_end() && (*p_ == ' ' || *p_ == '\t' || *p_ == '\n' || *p_ == '\r')) ++p_;
  }

  bool literal(const char* word) {
    const size_t n = strlen(word);
    if (static_cast<size_t>(end_ - p_) < n || memcmp(p_, word, n) != 0) return false;
    p_ += n;
    return true;
  }

  bool value(int depth) {
    if (at_end()) return false;
    switch (*p_) {
      case '{':
        return object(depth + 1);
      case '[':
        return array(depth + 1);
      case '"':
        return string();
      case 't':
        return literal("true");
      case 'f':
        return literal("false");
      case 'n':
        return literal("null");
      default:
        return number();
    }
  }

  bool object(int depth) {
    if (depth > kNestingLimit) return false;
    ++p_;  // '{'
    skip_ws();
    if (peek() == '}') {
      ++p_;
      return true;
    }
    for (;;) {
      skip_ws();
      if (peek() != '"' || !string()) return false;
      ++members_;
      skip_ws();
      if (peek() != ':') return false;
      ++p_;
      skip_ws();
      if (!value(depth)) return false;
      skip_ws();
      if (peek() == ',') {
        ++p_;
        continue;
      }
      if (peek() == '}') {
        ++p_;
        return true;
      }
      return false;
    }
  }

  bool array(int depth) {
    if (depth > kNestingLimit) return false;
    ++p_;  // '['
    skip_ws();
    if (peek() == ']') {
      ++p_;
      return true;
    }
    for (;;) {
      skip_ws();
      if (!value(depth)) return false;
      skip_ws();
      if (peek() == ',') {
        ++p_;
        continue;
      }
      if (peek() == ']') {
        ++p_;
        return true;
      }
      return false;
    }
  }

  static bool is_hex(uint8_t c) {
    return (c >= '0' && c <= '9') || (c >= 'a' && c <= 'f') || (c >= 'A' && c <= 'F');
  }

  // One well-formed UTF-8 sequence of 2-4 bytes starting at p_ (lead byte >= 0x80), as accepted
  // by Python's strict UTF-8 decoder: no overlongs, no surrogates, nothing above U+10FFFF.
  bool utf8_sequence() {
    const uint8_t c = *p_;
    size_t extra;
    uint8_t lo = 0x80, hi = 0xBF;  // allowed range of the second byte
    if (c >= 0xC2 && c <= 0xDF) {
      extra = 1;
    } else if (c >= 0xE0 && c <= 0xEF) {
      extra = 2;
      if (c == 0xE0) lo = 0xA0;
      if (c == 0xED) hi = 0x9F;
    } else if (c >= 0xF0 && c <= 0xF4) {
      extra = 3;
      if (c == 0xF0) lo = 0x90;
      if (c == 0xF4) hi = 0x8F;
    } else {
      return false;
    }
    if (static_cast<size_t>(end_ - p_) < extra + 1) return false;
    if (p_[1] < lo || p_[1] > hi) return false;
    for (size_t i = 2; i <= extra; ++i) {
      if (p_[i] < 0x80 || p_[i] > 0xBF) return false;
    }
    p_ += extra + 1;
    return true;
  }

  bool string() {
    ++p_;  // opening quote
    while (!at_end()) {
      const uint8_t c = *p_;
      if (c == '"') {
        ++p_;
        return true;
      }
      if (c < 0x20) return false;  // control characters must be escaped
      if (c == '\\') {
        ++p_;
        if (at_end()) return false;
        const uint8_t e = *p_;
        if (e == 'u') {
          if (end_ - p_ < 5) return false;
          for (int i = 1; i <= 4; ++i) {
            if (!is_hex(p_[i])) return false;
          }
          p_ += 5;
        } else if (e == '"' || e == '\\' || e == '/' || e == 'b' || e == 'f' || e == 'n' ||
                   e == 'r' || e == 't') {
          ++p_;
        } else {
          return false;
        }
        continue;
      }
      if (c < 0x80) {
        ++p_;
        continue;
      }
      if (!utf8_sequence()) return false;
    }
    return false;  // unterminated
  }

  bool digits() {
    if (at_end() || *p_ < '0' || *p_ > '9') return false;
    while (!at_end() && *p_ >= '0' && *p_ <= '9') ++p_;
    return true;
  }

  bool number() {
    if (peek() == '-') ++p_;
    if (peek() == '0') {
      ++p_;
    } else if (!digits()) {
      return false;
    }
    if (peek() == '.') {
      ++p_;
      if (!digits()) return false;
    }
    if (peek() == 'e' || peek() == 'E') {
      ++p_;
      if (peek() == '+' || peek() == '-') ++p_;
      if (!digits()) return false;
    }
    return true;
  }
};

uint32_t count_object_members(JsonVariantConst v) {
  uint32_t n = 0;
  if (v.is<JsonObjectConst>()) {
    for (JsonPairConst kv : v.as<JsonObjectConst>()) {
      ++n;
      n += count_object_members(kv.value());
    }
  } else if (v.is<JsonArrayConst>()) {
    for (JsonVariantConst item : v.as<JsonArrayConst>()) n += count_object_members(item);
  }
  return n;
}

// Steps 1 and 2: size, then a strict JSON object.
Error decode_object(const char* payload, size_t length, JsonDocument& doc) {
  if (length > kMaxPayloadBytes) return make_error(Failure::Size);
  if (payload == nullptr) return make_error(Failure::Json);
  StrictJsonScanner scanner(payload, length);
  if (!scanner.scan()) return make_error(Failure::Json);
  DeserializationError err = deserializeJson(doc, payload, length,
                                             DeserializationOption::NestingLimit(kNestingLimit));
  if (err) return make_error(Failure::Json);
  if (!doc.is<JsonObjectConst>()) return make_error(Failure::Json);
  // ArduinoJson keeps one member per key; fewer members than scanned means duplicate keys.
  if (count_object_members(doc.as<JsonVariantConst>()) != scanner.object_members()) {
    return make_error(Failure::Json);
  }
  return Error{};
}

// --- object field helpers ----------------------------------------------------------------------

bool find(JsonObjectConst obj, const char* key, JsonVariantConst& out) {
  for (JsonPairConst kv : obj) {
    if (str_eq(kv.key(), key)) {
      out = kv.value();
      return true;
    }
  }
  return false;
}

bool has(JsonObjectConst obj, const char* key) {
  JsonVariantConst ignored;
  return find(obj, key, ignored);
}

bool is_json_string(JsonVariantConst v) { return v.is<const char*>(); }

// JSON Schema "integer": a number with a zero fractional part (so 300.0 counts), never a bool.
bool json_integer_in(JsonVariantConst v, int64_t lo, int64_t hi, int64_t& out) {
  if (v.is<bool>()) return false;
  if (v.is<int64_t>()) {
    const int64_t x = v.as<int64_t>();
    if (x < lo || x > hi) return false;
    out = x;
    return true;
  }
  if (v.is<uint64_t>()) return false;  // above INT64_MAX: outside every range used here
  if (v.is<double>()) {
    const double d = v.as<double>();
    if (!isfinite(d) || d != floor(d)) return false;
    if (d < static_cast<double>(lo) || d > static_cast<double>(hi)) return false;
    out = static_cast<int64_t>(d);
    return true;
  }
  return false;
}

bool command_id_text_ok(const char* s, size_t n) {
  if (n < 1 || n > kCommandIdMaxLen) return false;
  for (size_t i = 0; i < n; ++i) {
    const char c = s[i];
    const bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                    c == '-';
    if (!ok) return false;
  }
  return true;
}

// Copies a schema-valid CommandId. Returns false when the value is not one.
bool take_command_id(JsonVariantConst v, char (&out)[kCommandIdMaxLen + 1]) {
  if (!is_json_string(v)) return false;
  JsonString s = v.as<JsonString>();
  if (!command_id_text_ok(s.c_str(), s.size())) return false;
  memcpy(out, s.c_str(), s.size());
  out[s.size()] = '\0';
  return true;
}

template <size_t N>
bool enum_value(JsonVariantConst v, const char* const (&names)[N], size_t& index) {
  return is_json_string(v) && lookup(v.as<JsonString>(), names, index);
}

// additionalProperties: false. Reports the lexicographically smallest undeclared key, like the
// Python codec (which reports sorted(undeclared)[0]).
template <size_t N>
bool undeclared_key(JsonObjectConst obj, const char* const (&allowed)[N], Error& err) {
  bool found = false;
  JsonString best;
  for (JsonPairConst kv : obj) {
    JsonString k = kv.key();
    size_t ignored;
    if (lookup(k, allowed, ignored)) continue;
    if (!found) {
      best = k;
      found = true;
      continue;
    }
    const size_t n = k.size() < best.size() ? k.size() : best.size();
    const int c = memcmp(k.c_str(), best.c_str(), n);
    if (c < 0 || (c == 0 && k.size() < best.size())) best = k;
  }
  if (found) err = make_error(Failure::Schema, best.c_str(), best.size() == 0 ? 0 : best.size());
  return found;
}

// --- topics ------------------------------------------------------------------------------------

bool starts_with(const char* s, const char* prefix, const char*& rest) {
  const size_t n = strlen(prefix);
  if (strncmp(s, prefix, n) != 0) return false;
  rest = s + n;
  return true;
}

// Splits "<segment>/<suffix>" where neither part contains '/' and the segment is non-empty.
bool split_segment(const char* rest, char* segment, size_t seg_cap, const char*& suffix) {
  const char* slash = strchr(rest, '/');
  if (slash == nullptr || slash == rest) return false;
  if (strchr(slash + 1, '/') != nullptr) return false;
  const size_t n = static_cast<size_t>(slash - rest);
  if (n >= seg_cap) {
    // Too long to be any allowed segment; keep a truncated copy so the caller reports it.
    memcpy(segment, rest, seg_cap - 1);
    segment[seg_cap - 1] = '\0';
  } else {
    memcpy(segment, rest, n);
    segment[n] = '\0';
  }
  suffix = slash + 1;
  return true;
}

// --- builders ----------------------------------------------------------------------------------

Error finish(JsonDocument& doc, char* out, size_t cap, size_t& length) {
  length = 0;
  if (doc.overflowed()) return make_error(Failure::Size);
  const size_t n = measureJson(doc);
  if (n > kMaxPayloadBytes || out == nullptr || n + 1 > cap) return make_error(Failure::Size);
  length = serializeJson(doc, out, cap);
  return Error{};
}

void set_flight_level(JsonDocument& doc, FlightLevel fl) {
  if (fl.present) {
    doc["flight_level_ft"] = fl.ft;
  } else {
    doc["flight_level_ft"] = nullptr;
  }
}

bool flight_level_ok(FlightLevel fl) { return !fl.present || fl.ft <= kMaxFlightLevelFt; }

bool node_ok(Node n) { return static_cast<size_t>(n) < kNodeCount; }

template <typename E, size_t N>
bool enum_ok(E v, const char* const (&)[N]) {
  return static_cast<size_t>(v) < N;
}

void event_header(JsonDocument& doc, const EventHeader& h, const char* type) {
  doc["schema"] = kEventSchema;
  doc["unit_id"] = to_string(h.unit_id);
  doc["seq"] = h.seq;
  doc["ts_ms"] = h.ts_ms;
  doc["type"] = type;
}

Error check_header(const EventHeader& h) {
  if (!enum_ok(h.unit_id, kUnitIdNames)) return schema_error("unit_id");
  return Error{};
}

}  // namespace

// --- names ---------------------------------------------------------------------------------------

const char* failure_name(Failure f) {
  switch (f) {
    case Failure::None:
      return "none";
    case Failure::Size:
      return "size";
    case Failure::Json:
      return "json";
    case Failure::Topic:
      return "topic";
    case Failure::Version:
      return "version";
    case Failure::Schema:
      return "schema";
  }
  return "";
}

const char* to_string(Node v) { return name_of(v, kNodeNames); }
const char* to_string(UnitId v) { return name_of(v, kUnitIdNames); }
const char* to_string(UnitStatus v) { return name_of(v, kUnitStatusNames); }
const char* to_string(UnitCmd v) { return name_of(v, kUnitCmdNames); }
const char* to_string(EndAction v) { return name_of(v, kEndActionNames); }
const char* to_string(AuxPattern v) { return name_of(v, kAuxPatternNames); }
const char* to_string(Sector v) { return name_of(v, kSectorNames); }
const char* to_string(SectorCmd v) { return name_of(v, kSectorCmdNames); }
const char* to_string(PadState v) { return name_of(v, kPadStateNames); }
const char* to_string(AlertTrigger v) { return name_of(v, kAlertTriggerNames); }
const char* to_string(FaultCause v) { return name_of(v, kFaultCauseNames); }
const char* to_string(RejectReason v) { return name_of(v, kRejectReasonNames); }

bool parse_node(const char* text, Node& out) {
  size_t i;
  if (!lookup_cstr(text, kNodeNames, i)) return false;
  out = static_cast<Node>(i);
  return true;
}

bool parse_unit_id(const char* text, UnitId& out) {
  size_t i;
  if (!lookup_cstr(text, kUnitIdNames, i)) return false;
  out = static_cast<UnitId>(i);
  return true;
}

// --- grid ----------------------------------------------------------------------------------------

bool nodes_adjacent(Node a, Node b) {
  if (!node_ok(a) || !node_ok(b)) return false;
  const int ia = static_cast<int>(a), ib = static_cast<int>(b);
  const int ca = ia / 4, ra = ia % 4, cb = ib / 4, rb = ib % 4;
  const int dc = ca > cb ? ca - cb : cb - ca;
  const int dr = ra > rb ? ra - rb : rb - ra;
  return dc + dr == 1;
}

bool format_edge_id(Node a, Node b, char* out, size_t cap) {
  if (out == nullptr || cap < 6 || !nodes_adjacent(a, b)) return false;
  // Node order equals lexicographic order of the names (column letter, then row digit).
  const Node lo = static_cast<int>(a) < static_cast<int>(b) ? a : b;
  const Node hi = lo == a ? b : a;
  const char* l = to_string(lo);
  const char* h = to_string(hi);
  out[0] = l[0];
  out[1] = l[1];
  out[2] = '_';
  out[3] = h[0];
  out[4] = h[1];
  out[5] = '\0';
  return true;
}

bool is_edge_id(const char* text) {
  if (text == nullptr || strlen(text) != 5 || text[2] != '_') return false;
  const char a[3] = {text[0], text[1], '\0'};
  const char b[3] = {text[3], text[4], '\0'};
  Node na, nb;
  if (!parse_node(a, na) || !parse_node(b, nb)) return false;
  return static_cast<int>(na) < static_cast<int>(nb) && nodes_adjacent(na, nb);
}

bool is_edge_id_or_empty(const char* text) {
  return text != nullptr && (text[0] == '\0' || is_edge_id(text));
}

bool is_reported_edge_id(const char* text) {
  if (text == nullptr) return false;
  const size_t n = strlen(text);
  if (n > kReportedEdgeIdMaxLen) return false;
  for (size_t i = 0; i < n; ++i) {
    const char c = text[i];
    const bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') ||
                    c == '_';
    if (!ok) return false;
  }
  return true;
}

bool is_command_id(const char* text) {
  return text != nullptr && command_id_text_ok(text, strlen(text));
}

// --- topics --------------------------------------------------------------------------------------

Error parse_topic(const char* topic, TopicInfo& out) {
  if (topic == nullptr) return make_error(Failure::Topic);
  const char* rest;
  char segment[16];
  const char* suffix;
  if (starts_with(topic, "fleet/units/", rest)) {
    if (!split_segment(rest, segment, sizeof segment, suffix)) return make_error(Failure::Topic);
    TopicKind kind;
    if (strcmp(suffix, "telemetry") == 0) {
      kind = TopicKind::Telemetry;
    } else if (strcmp(suffix, "event") == 0) {
      kind = TopicKind::Event;
    } else if (strcmp(suffix, "cmd") == 0) {
      kind = TopicKind::UnitCmd;
    } else {
      return make_error(Failure::Topic);
    }
    UnitId unit;
    if (!parse_unit_id(segment, unit) || strlen(rest) != strlen(segment) + 1 + strlen(suffix)) {
      return make_error(Failure::Topic, "unit_id");
    }
    out.kind = kind;
    out.unit = unit;
    return Error{};
  }
  if (starts_with(topic, "fleet/sectors/", rest)) {
    if (!split_segment(rest, segment, sizeof segment, suffix)) return make_error(Failure::Topic);
    TopicKind kind;
    if (strcmp(suffix, "alert") == 0) {
      kind = TopicKind::SectorAlert;
    } else if (strcmp(suffix, "cmd") == 0) {
      kind = TopicKind::SectorCmd;
    } else {
      return make_error(Failure::Topic);
    }
    size_t i;
    const bool full = strlen(rest) == strlen(segment) + 1 + strlen(suffix);
    if (!full || !lookup_cstr(segment, kSectorNames, i)) {
      return make_error(Failure::Topic, "sector");
    }
    const Sector sector = static_cast<Sector>(i);
    if (kind == TopicKind::SectorAlert && sector != Sector::D2) {
      return make_error(Failure::Topic, "sector");
    }
    out.kind = kind;
    out.sector = sector;
    return Error{};
  }
  return make_error(Failure::Topic);
}

bool format_unit_topic(UnitId unit, TopicKind kind, char* out, size_t cap) {
  const char* suffix;
  switch (kind) {
    case TopicKind::Telemetry:
      suffix = "telemetry";
      break;
    case TopicKind::Event:
      suffix = "event";
      break;
    case TopicKind::UnitCmd:
      suffix = "cmd";
      break;
    default:
      return false;
  }
  if (out == nullptr || !enum_ok(unit, kUnitIdNames)) return false;
  const int n = snprintf(out, cap, "fleet/units/%s/%s", to_string(unit), suffix);
  return n > 0 && static_cast<size_t>(n) < cap;
}

bool format_sector_topic(Sector sector, TopicKind kind, char* out, size_t cap) {
  const char* suffix;
  switch (kind) {
    case TopicKind::SectorAlert:
      if (sector != Sector::D2) return false;
      suffix = "alert";
      break;
    case TopicKind::SectorCmd:
      suffix = "cmd";
      break;
    default:
      return false;
  }
  if (out == nullptr || !enum_ok(sector, kSectorNames)) return false;
  const int n = snprintf(out, cap, "fleet/sectors/%s/%s", to_string(sector), suffix);
  return n > 0 && static_cast<size_t>(n) < cap;
}

// --- unit commands -------------------------------------------------------------------------------

Error parse_unit_command(const char* topic, const char* payload, size_t length,
                         UnitCommand& out) {
  out = UnitCommand{};
  JsonDocument doc;
  Error err = decode_object(payload, length, doc);
  if (!err.ok()) return err;
  JsonObjectConst obj = doc.as<JsonObjectConst>();

  TopicInfo info;
  err = parse_topic(topic, info);
  if (!err.ok()) return err;
  if (info.kind != TopicKind::UnitCmd) return make_error(Failure::Topic);

  // Salvage the command id first so a rejection can name the command (7.2).
  JsonVariantConst v;
  if (find(obj, "command_id", v)) out.has_command_id = take_command_id(v, out.command_id);

  if (!find(obj, "schema", v) || !is_json_string(v) || !str_eq(v.as<JsonString>(), kUnitCmdSchema)) {
    return make_error(Failure::Version, "schema");
  }

  // Top-level schema: required, then properties (schema file order).
  static const char* const kRequired[] = {"unit_id", "command_id", "cmd"};
  for (const char* key : kRequired) {
    if (!has(obj, key)) return schema_error(key);
  }
  size_t unit_index, cmd_index;
  find(obj, "unit_id", v);
  if (!enum_value(v, kUnitIdNames, unit_index)) return schema_error("unit_id");
  if (!out.has_command_id) return schema_error("command_id");
  find(obj, "cmd", v);
  if (!enum_value(v, kUnitCmdNames, cmd_index)) return schema_error("cmd");
  const UnitCmd cmd = static_cast<UnitCmd>(cmd_index);

  // The oneOf branch selected by `cmd`: additionalProperties, required, properties.
  switch (cmd) {
    case UnitCmd::Route: {
      static const char* const kAllowed[] = {"schema",    "unit_id",         "command_id", "cmd",
                                             "waypoints", "flight_level_ft", "end_action"};
      if (undeclared_key(obj, kAllowed, err)) return err;
      if (!find(obj, "waypoints", v) || !v.is<JsonArrayConst>()) return schema_error("waypoints");
      JsonArrayConst wps = v.as<JsonArrayConst>();
      const size_t n = wps.size();
      if (n < 1 || n > kMaxWaypoints) return schema_error("waypoints");
      size_t k = 0;
      for (JsonVariantConst wp : wps) {
        size_t node_index;
        if (!enum_value(wp, kNodeNames, node_index)) return schema_error("waypoints");
        out.waypoints[k++] = static_cast<Node>(node_index);
      }
      out.waypoint_count = static_cast<uint8_t>(n);
      if (find(obj, "flight_level_ft", v) && !v.isNull()) {
        int64_t ft;
        if (!json_integer_in(v, 0, kMaxFlightLevelFt, ft)) return schema_error("flight_level_ft");
        out.flight_level = FlightLevel::feet(static_cast<uint16_t>(ft));
      }
      if (find(obj, "end_action", v)) {
        size_t ea;
        if (!enum_value(v, kEndActionNames, ea)) return schema_error("end_action");
        out.end_action = static_cast<EndAction>(ea);
      }
      break;
    }
    case UnitCmd::Halt:
    case UnitCmd::Recover: {
      static const char* const kAllowed[] = {"schema", "unit_id", "command_id", "cmd"};
      if (undeclared_key(obj, kAllowed, err)) return err;
      break;
    }
    case UnitCmd::AuxAction: {
      static const char* const kAllowed[] = {"schema", "unit_id", "command_id", "cmd", "pattern"};
      if (undeclared_key(obj, kAllowed, err)) return err;
      size_t pattern;
      if (!find(obj, "pattern", v) || !enum_value(v, kAuxPatternNames, pattern)) {
        return schema_error("pattern");
      }
      out.pattern = static_cast<AuxPattern>(pattern);
      break;
    }
  }

  // Payload identifier must equal the topic segment (2.4).
  const UnitId unit = static_cast<UnitId>(unit_index);
  if (unit != info.unit) return make_error(Failure::Topic, "unit_id");

  out.unit_id = unit;
  out.cmd = cmd;
  return Error{};
}

// --- sector commands -----------------------------------------------------------------------------

Error parse_sector_command(const char* topic, const char* payload, size_t length,
                           SectorCommand& out) {
  out = SectorCommand{};
  JsonDocument doc;
  Error err = decode_object(payload, length, doc);
  if (!err.ok()) return err;
  JsonObjectConst obj = doc.as<JsonObjectConst>();

  TopicInfo info;
  err = parse_topic(topic, info);
  if (!err.ok()) return err;
  if (info.kind != TopicKind::SectorCmd) return make_error(Failure::Topic);

  JsonVariantConst v;
  if (find(obj, "command_id", v)) out.has_command_id = take_command_id(v, out.command_id);

  if (!find(obj, "schema", v) || !is_json_string(v) ||
      !str_eq(v.as<JsonString>(), kSectorCmdSchema)) {
    return make_error(Failure::Version, "schema");
  }

  static const char* const kRequired[] = {"sector", "command_id", "cmd"};
  for (const char* key : kRequired) {
    if (!has(obj, key)) return schema_error(key);
  }
  size_t sector_index, cmd_index;
  find(obj, "sector", v);
  if (!enum_value(v, kSectorNames, sector_index)) return schema_error("sector");
  if (!out.has_command_id) return schema_error("command_id");
  find(obj, "cmd", v);
  if (!enum_value(v, kSectorCmdNames, cmd_index)) return schema_error("cmd");
  const Sector sector = static_cast<Sector>(sector_index);
  const SectorCmd cmd = static_cast<SectorCmd>(cmd_index);

  // allOf if/then branch selected by `cmd`: additionalProperties, required, properties.
  if (cmd == SectorCmd::Complete) {
    static const char* const kAllowed[] = {"schema", "sector", "command_id", "cmd"};
    if (undeclared_key(obj, kAllowed, err)) return err;
    if (sector != Sector::D2) return schema_error("sector");  // COMPLETE only for D2 (8.4)
  } else {
    static const char* const kAllowed[] = {"schema", "sector", "command_id", "cmd", "state"};
    if (undeclared_key(obj, kAllowed, err)) return err;
    if (!has(obj, "state")) return schema_error("state");
    if (sector != Sector::A1 && sector != Sector::A4) {
      return schema_error("sector");  // PAD_STATE only for the Vertiport_Pads (8.8)
    }
    size_t state;
    find(obj, "state", v);
    if (!enum_value(v, kPadStateNames, state)) return schema_error("state");
    out.state = static_cast<PadState>(state);
  }

  if (sector != info.sector) return make_error(Failure::Topic, "sector");

  out.sector = sector;
  out.cmd = cmd;
  return Error{};
}

// --- telemetry -----------------------------------------------------------------------------------

Error build_telemetry(const Telemetry& t, char* out, size_t cap, size_t& length) {
  length = 0;
  if (!enum_ok(t.unit_id, kUnitIdNames)) return schema_error("unit_id");
  if (!node_ok(t.node)) return schema_error("node");
  if (!is_edge_id_or_empty(t.edge_id)) return schema_error("edge_id");
  if (!enum_ok(t.status, kUnitStatusNames)) return schema_error("status");
  if (t.battery_pct > 100) return schema_error("battery_pct");
  if (!flight_level_ok(t.flight_level)) return schema_error("flight_level_ft");
  JsonDocument doc;
  doc["schema"] = kTelemetrySchema;
  doc["unit_id"] = to_string(t.unit_id);
  doc["seq"] = t.seq;
  doc["ts_ms"] = t.ts_ms;
  doc["node"] = to_string(t.node);
  doc["edge_id"] = t.edge_id;
  doc["status"] = to_string(t.status);
  doc["battery_pct"] = t.battery_pct;
  set_flight_level(doc, t.flight_level);
  return finish(doc, out, cap, length);
}

// --- events --------------------------------------------------------------------------------------

Error build_node_reached(const EventHeader& h, Node node, char* out, size_t cap,
                         size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!node_ok(node)) return schema_error("node");
  JsonDocument doc;
  event_header(doc, h, "NODE_REACHED");
  doc["node"] = to_string(node);
  return finish(doc, out, cap, length);
}

Error build_route_complete(const EventHeader& h, const char* command_id, Node node, char* out,
                           size_t cap, size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!is_command_id(command_id)) return schema_error("command_id");
  if (!node_ok(node)) return schema_error("node");
  JsonDocument doc;
  event_header(doc, h, "ROUTE_COMPLETE");
  doc["command_id"] = command_id;
  doc["node"] = to_string(node);
  return finish(doc, out, cap, length);
}

Error build_fault_obstacle(const EventHeader& h, const char* edge_id, Node node,
                           FlightLevel flight_level, FaultCause cause, char* out, size_t cap,
                           size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!is_reported_edge_id(edge_id)) return schema_error("edge_id");
  if (!node_ok(node)) return schema_error("node");
  if (!flight_level_ok(flight_level)) return schema_error("flight_level_ft");
  if (!enum_ok(cause, kFaultCauseNames)) return schema_error("cause");
  JsonDocument doc;
  event_header(doc, h, "FAULT_OBSTACLE");
  doc["edge_id"] = edge_id;
  doc["node"] = to_string(node);
  set_flight_level(doc, flight_level);
  doc["cause"] = to_string(cause);
  return finish(doc, out, cap, length);
}

Error build_cmd_rejected(const EventHeader& h, const char* command_id, RejectReason reason,
                         char* out, size_t cap, size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!is_command_id(command_id)) return schema_error("command_id");
  if (!enum_ok(reason, kRejectReasonNames)) return schema_error("reason");
  JsonDocument doc;
  event_header(doc, h, "CMD_REJECTED");
  doc["command_id"] = command_id;
  doc["reason"] = to_string(reason);
  return finish(doc, out, cap, length);
}

Error build_recovered(const EventHeader& h, Node node, char* out, size_t cap, size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!node_ok(node)) return schema_error("node");
  JsonDocument doc;
  event_header(doc, h, "RECOVERED");
  doc["node"] = to_string(node);
  return finish(doc, out, cap, length);
}

Error build_halted(const EventHeader& h, const char* command_id, Node node, const char* edge_id,
                   FlightLevel flight_level, char* out, size_t cap, size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!is_command_id(command_id)) return schema_error("command_id");
  if (!node_ok(node)) return schema_error("node");
  if (!is_edge_id_or_empty(edge_id)) return schema_error("edge_id");
  if (!flight_level_ok(flight_level)) return schema_error("flight_level_ft");
  JsonDocument doc;
  event_header(doc, h, "HALTED");
  doc["command_id"] = command_id;
  doc["node"] = to_string(node);
  doc["edge_id"] = edge_id;
  set_flight_level(doc, flight_level);
  return finish(doc, out, cap, length);
}

Error build_aux_done(const EventHeader& h, const char* command_id, char* out, size_t cap,
                     size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  if (!is_command_id(command_id)) return schema_error("command_id");
  JsonDocument doc;
  event_header(doc, h, "AUX_DONE");
  doc["command_id"] = command_id;
  return finish(doc, out, cap, length);
}

Error build_position_lost(const EventHeader& h, char* out, size_t cap, size_t& length) {
  length = 0;
  Error err = check_header(h);
  if (!err.ok()) return err;
  JsonDocument doc;
  event_header(doc, h, "POSITION_LOST");
  return finish(doc, out, cap, length);
}

Error build_status_offline(UnitId unit_id, bool lwt, char* out, size_t cap, size_t& length) {
  length = 0;
  if (!enum_ok(unit_id, kUnitIdNames)) return schema_error("unit_id");
  JsonDocument doc;
  doc["schema"] = kEventSchema;
  doc["unit_id"] = to_string(unit_id);
  doc["seq"] = nullptr;
  doc["ts_ms"] = nullptr;
  doc["type"] = "STATUS_OFFLINE";
  doc["lwt"] = lwt;
  return finish(doc, out, cap, length);
}

// --- sector alert --------------------------------------------------------------------------------

Error build_sector_alert(AlertTrigger trigger, uint64_t ts_ms, char* out, size_t cap,
                         size_t& length) {
  length = 0;
  if (!enum_ok(trigger, kAlertTriggerNames)) return schema_error("trigger");
  JsonDocument doc;
  doc["schema"] = kSectorAlertSchema;
  doc["sector"] = "D2";
  doc["trigger"] = to_string(trigger);
  doc["ts_ms"] = ts_ms;
  return finish(doc, out, cap, length);
}

}  // namespace contract
}  // namespace boneyard
