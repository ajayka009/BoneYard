// Unit provisioning: Unit ID, Home_Node, Wi-Fi and broker credentials (task 14.3).
//
// The values live in the ESP32 NVS (namespace "boneyard") and are written over the USB serial
// console, so no credential is ever compiled into the binary or committed. The broker username
// is the Unit ID (the HARDWARE-mode ACL patterns use %u = unit1 / unit2), and the password is
// the Unit's entry in deploy/hardware/secrets/credentials.json from make_credentials.py.
//
// Keys (NVS keys are at most 15 characters):
//   unit_id     unit1 | unit2                                  required
//   home_node   Grid Node A1..D4                               required
//   home_head   N | E | S | W, facing when parked at home      optional, default N
//   wifi_ssid   1..32 printable characters                     required
//   wifi_pass   8..63 printable characters (WPA2-PSK)          required, secret
//   mqtt_uri    mqtt://host[:port], up to 128 characters       required
//   mqtt_pass   1..64 printable characters                     required, secret
//
// Serial console (one command per line):
//   show                 list every key; secrets print only "<set>" or "<unset>"
//   set <key> <value>    validate and store one key (the value is the rest of the line)
//   erase                remove every key
//   status               runtime state (no secrets)
//   reboot               restart; new provisioning takes effect at boot
//
// Hardware-free so the native Unity tests can run it; the NVS adapter is in src/unit/main.cpp.

#pragma once

#include <stddef.h>
#include <stdint.h>

#include "contract.h"
#include "unit_core.h"

namespace boneyard {
namespace unit {

constexpr size_t kSsidMax = 32;
constexpr size_t kWifiPassMin = 8;
constexpr size_t kWifiPassMax = 63;
constexpr size_t kMqttUriMax = 128;
constexpr size_t kMqttPassMax = 64;
constexpr size_t kSettingValueMax = 128;  // longest value of any key

extern const char* const kKeyUnitId;
extern const char* const kKeyHomeNode;
extern const char* const kKeyHomeHeading;
extern const char* const kKeyWifiSsid;
extern const char* const kKeyWifiPass;
extern const char* const kKeyMqttUri;
extern const char* const kKeyMqttPass;

// All keys, in `show` order.
constexpr size_t kProvisioningKeyCount = 7;
extern const char* const kProvisioningKeys[kProvisioningKeyCount];

bool is_provisioning_key(const char* key);
bool is_secret_key(const char* key);
// True when `key` is known and `value` is valid for it.
bool validate_setting(const char* key, const char* value);

// Key-value storage (NVS on the ESP32, a map in tests).
class IKeyValueStore {
 public:
  virtual ~IKeyValueStore() = default;
  // Copies the value of `key` into `out` (NUL-terminated). False when absent or too long.
  virtual bool get(const char* key, char* out, size_t cap) = 0;
  virtual bool put(const char* key, const char* value) = 0;
  virtual bool erase_all() = 0;
};

struct Provisioning {
  contract::UnitId unit_id = contract::UnitId::Unit1;
  contract::Node home_node = contract::Node::A1;
  Heading home_heading = Heading::North;
  char wifi_ssid[kSsidMax + 1] = {0};
  char wifi_pass[kWifiPassMax + 1] = {0};
  char mqtt_uri[kMqttUriMax + 1] = {0};
  char mqtt_pass[kMqttPassMax + 1] = {0};
};

struct ProvisioningResult {
  bool ok = false;
  const char* key = nullptr;  // first missing or invalid key when !ok
  bool missing = false;       // true: absent; false: present but invalid
};

// Reads and validates every key. On failure `out` is unspecified and must not be used.
ProvisioningResult load_provisioning(IKeyValueStore& store, Provisioning& out);

// Serial console line.
enum class ConsoleVerb : uint8_t { Empty, Show, Set, Erase, Status, Reboot, Unknown };

struct ConsoleCommand {
  ConsoleVerb verb = ConsoleVerb::Empty;
  const char* key = nullptr;    // Set only
  const char* value = nullptr;  // Set only; nullptr when missing
};

// Parses one console line in place (modifies `line`). Leading and trailing whitespace is
// trimmed; the value of `set` is the rest of the line after the key, so an SSID may contain
// spaces.
ConsoleCommand parse_console_line(char* line);

}  // namespace unit
}  // namespace boneyard
