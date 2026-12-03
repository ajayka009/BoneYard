// Unit provisioning validation and the serial console parser. See provisioning.h.
#include "provisioning.h"

#include <ctype.h>
#include <string.h>

namespace boneyard {
namespace unit {

const char* const kKeyUnitId = "unit_id";
const char* const kKeyHomeNode = "home_node";
const char* const kKeyHomeHeading = "home_head";
const char* const kKeyWifiSsid = "wifi_ssid";
const char* const kKeyWifiPass = "wifi_pass";
const char* const kKeyMqttUri = "mqtt_uri";
const char* const kKeyMqttPass = "mqtt_pass";

const char* const kProvisioningKeys[kProvisioningKeyCount] = {
    kKeyUnitId, kKeyHomeNode, kKeyHomeHeading, kKeyWifiSsid,
    kKeyWifiPass, kKeyMqttUri, kKeyMqttPass,
};

namespace {

bool same(const char* a, const char* b) { return a != nullptr && strcmp(a, b) == 0; }

bool printable(const char* s, size_t min_len, size_t max_len) {
  const size_t n = strlen(s);
  if (n < min_len || n > max_len) return false;
  for (size_t i = 0; i < n; ++i) {
    const unsigned char c = static_cast<unsigned char>(s[i]);
    if (c < 0x20 || c > 0x7e) return false;
  }
  return true;
}

bool parse_heading(const char* s, Heading& out) {
  if (same(s, "N")) out = Heading::North;
  else if (same(s, "E")) out = Heading::East;
  else if (same(s, "S")) out = Heading::South;
  else if (same(s, "W")) out = Heading::West;
  else return false;
  return true;
}

// mqtt://host[:port]; host of [A-Za-z0-9.-], port 1..65535. Plain MQTT only: the HARDWARE
// broker listens on 1883 on the lab LAN (TLS would need a provisioned CA certificate).
bool valid_mqtt_uri(const char* s) {
  static const char kScheme[] = "mqtt://";
  const size_t n = strlen(s);
  if (n > kMqttUriMax || strncmp(s, kScheme, sizeof kScheme - 1) != 0) return false;
  const char* p = s + sizeof kScheme - 1;
  const char* host = p;
  while (*p != '\0' && (isalnum(static_cast<unsigned char>(*p)) || *p == '.' || *p == '-')) ++p;
  if (p == host) return false;
  if (*p == '\0') return true;
  if (*p != ':') return false;
  ++p;
  if (*p == '\0') return false;
  uint32_t port = 0;
  for (int digits = 0; *p != '\0'; ++p, ++digits) {
    if (!isdigit(static_cast<unsigned char>(*p)) || digits >= 5) return false;
    port = port * 10 + static_cast<uint32_t>(*p - '0');
  }
  return port >= 1 && port <= 65535;
}

char* trim(char* s) {
  while (*s != '\0' && isspace(static_cast<unsigned char>(*s))) ++s;
  char* end = s + strlen(s);
  while (end > s && isspace(static_cast<unsigned char>(end[-1]))) --end;
  *end = '\0';
  return s;
}

}  // namespace

bool is_provisioning_key(const char* key) {
  for (const char* k : kProvisioningKeys) {
    if (same(key, k)) return true;
  }
  return false;
}

bool is_secret_key(const char* key) { return same(key, kKeyWifiPass) || same(key, kKeyMqttPass); }

bool validate_setting(const char* key, const char* value) {
  if (key == nullptr || value == nullptr) return false;
  if (same(key, kKeyUnitId)) {
    contract::UnitId u;
    return contract::parse_unit_id(value, u);
  }
  if (same(key, kKeyHomeNode)) {
    contract::Node n;
    return contract::parse_node(value, n);
  }
  if (same(key, kKeyHomeHeading)) {
    Heading h;
    return parse_heading(value, h);
  }
  if (same(key, kKeyWifiSsid)) return printable(value, 1, kSsidMax);
  if (same(key, kKeyWifiPass)) return printable(value, kWifiPassMin, kWifiPassMax);
  if (same(key, kKeyMqttUri)) return valid_mqtt_uri(value);
  if (same(key, kKeyMqttPass)) return printable(value, 1, kMqttPassMax);
  return false;
}

ProvisioningResult load_provisioning(IKeyValueStore& store, Provisioning& out) {
  ProvisioningResult r;
  char value[kSettingValueMax + 1];
  for (const char* key : kProvisioningKeys) {
    value[0] = '\0';
    const bool present = store.get(key, value, sizeof value);
    if (!present) {
      if (same(key, kKeyHomeHeading)) {
        out.home_heading = Heading::North;  // optional
        continue;
      }
      r.key = key;
      r.missing = true;
      return r;
    }
    if (!validate_setting(key, value)) {
      r.key = key;
      r.missing = false;
      return r;
    }
    if (same(key, kKeyUnitId)) {
      contract::parse_unit_id(value, out.unit_id);
    } else if (same(key, kKeyHomeNode)) {
      contract::parse_node(value, out.home_node);
    } else if (same(key, kKeyHomeHeading)) {
      parse_heading(value, out.home_heading);
    } else if (same(key, kKeyWifiSsid)) {
      strcpy(out.wifi_ssid, value);  // length checked by validate_setting
    } else if (same(key, kKeyWifiPass)) {
      strcpy(out.wifi_pass, value);
    } else if (same(key, kKeyMqttUri)) {
      strcpy(out.mqtt_uri, value);
    } else if (same(key, kKeyMqttPass)) {
      strcpy(out.mqtt_pass, value);
    }
  }
  r.ok = true;
  return r;
}

ConsoleCommand parse_console_line(char* line) {
  ConsoleCommand c;
  char* s = trim(line);
  if (*s == '\0') return c;
  char* rest = s;
  while (*rest != '\0' && !isspace(static_cast<unsigned char>(*rest))) ++rest;
  if (*rest != '\0') *rest++ = '\0';
  rest = trim(rest);

  if (same(s, "show") && *rest == '\0') c.verb = ConsoleVerb::Show;
  else if (same(s, "erase") && *rest == '\0') c.verb = ConsoleVerb::Erase;
  else if (same(s, "status") && *rest == '\0') c.verb = ConsoleVerb::Status;
  else if (same(s, "reboot") && *rest == '\0') c.verb = ConsoleVerb::Reboot;
  else if (same(s, "set")) {
    c.verb = ConsoleVerb::Set;
    if (*rest == '\0') return c;  // no key
    char* value = rest;
    while (*value != '\0' && !isspace(static_cast<unsigned char>(*value))) ++value;
    if (*value != '\0') *value++ = '\0';
    c.key = rest;
    value = trim(value);
    if (*value != '\0') c.value = value;
  } else {
    c.verb = ConsoleVerb::Unknown;
  }
  return c;
}

}  // namespace unit
}  // namespace boneyard
