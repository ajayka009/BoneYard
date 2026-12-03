// BONE-YARD Unit_Firmware for the ESP32 DevKit (task 14.3; design "Unit_Firmware";
// Requirements 2.10, 7.3, 7.4, 7.6, 7.7, 7.13, 7.14).
//
// This file only wires hardware to the hardware-free libraries:
//   lib/contract     payload parsing and builders
//   lib/unit_core    the Unit state machine, reflex, HALT, Flight_Level (task 14.2)
//   lib/unit_wiring  outbox, provisioning, sensor conversions (this task)
//
// One binary for both apps and both roles (7.13): nothing here is app-specific. Ground-rover
// and UAV-proxy behaviour follow only from the generic command fields (ROUTE flight_level_ft
// and end_action, HALT, RECOVER, AUX_ACTION).
//
// FreeRTOS tasks:
//   reflex  core 1, highest priority, 10 ms   unit_core.reflex_tick(): VL53L0X in continuous mode
//                                              with a 20 ms timing budget; stop on < 100 mm, read
//                                              error, or 50 ms without a valid sample (7.3, 7.9)
//   motion  core 1, high priority,    5 ms    unit_core.motion_tick(): line following, Nodes,
//                                              line lost, MQTT-loss hold (7.6); battery at 1 Hz
//   net     core 0, normal priority,  event   unit_core.net_tick() (1 Hz telemetry, 7.7), outbox
//                                              hand-off to esp-mqtt, MQTT client start
//   esp-mqtt task (created by the client)     receive callback: commands are parsed there and
//                                              HALT calls unit_core.halt() directly (7.14)
//   loopTask (Arduino loop)                   serial provisioning console
//
// Lock order (no task takes them in another order, so no deadlock):
//   esp-mqtt API lock -> link mutex -> unit_core lock -> outbox lock.
// unit_core publishes into the Outbox only; the net task hands messages to esp-mqtt holding
// none of the other locks.
//
// HALT budget: the receive callback parses the payload (ArduinoJson, well under 10 ms for a
// <= 4,096-byte payload) and unit_core.halt() calls IMotor::stop() before it takes any lock.
// stop() writes four LEDC duty registers under a priority-inheritance mutex (microseconds), so
// propulsion stops well within the 50 ms budget. `status` on the console prints the measured
// worst-case command-handling and reflex-tick times.
//
// Credentials: Wi-Fi and broker credentials are read from NVS, written over the serial console
// (see lib/unit_wiring/src/provisioning.h). Nothing secret is compiled in, logged, or echoed.

#include <Arduino.h>
#include <Preferences.h>
#include <VL53L0X.h>
#include <WiFi.h>
#include <Wire.h>
#include <driver/ledc.h>
#include <esp_idf_version.h>
#include <esp_timer.h>
#include <mqtt_client.h>

#include <atomic>
#include <mutex>

#include "board_config.h"
#include "contract.h"
#include "outbox.h"
#include "provisioning.h"
#include "sensors.h"
#include "unit_core.h"

using namespace boneyard;
using namespace boneyard::unit;

static_assert(configTICK_RATE_HZ >= 1000, "the 5 ms motion and 10 ms reflex periods need a 1 kHz tick");

namespace {

// --- timing and MQTT settings ---------------------------------------------------------------------

constexpr uint32_t kReflexPeriodMs = 10;      // <= 20 ms ToF sampling (7.3)
constexpr uint32_t kMotionPeriodMs = 5;
constexpr uint32_t kNetWakeMs = 50;           // net task wakes at least this often
constexpr uint32_t kBatteryPeriodMs = 1000;
constexpr uint32_t kTofBudgetUs = 20000;      // VL53L0X timing budget, 20 ms
constexpr uint16_t kTofI2cTimeoutMs = 5;
constexpr int kMqttKeepaliveS = 5;            // <= 5 s (2.10)
constexpr int kMqttBufferBytes = 4096;        // Message_Codec limit (2.3)
constexpr int kMqttReconnectMs = 2000;
constexpr int kMqttNetworkTimeoutMs = 2500;
constexpr int kMqttTaskStack = 8192;          // command parsing runs in the receive callback
constexpr uint32_t kMqttStartRetryMs = 5000;

constexpr BaseType_t kCoreNet = 0;
constexpr BaseType_t kCoreRealtime = 1;
constexpr UBaseType_t kPrioReflex = configMAX_PRIORITIES - 1;
constexpr UBaseType_t kPrioMotion = configMAX_PRIORITIES - 3;
constexpr UBaseType_t kPrioMqtt = 10;  // above net: the receive callback carries HALT
constexpr UBaseType_t kPrioNet = 5;
constexpr uint32_t kStackReflex = 6144;
constexpr uint32_t kStackMotion = 6144;
constexpr uint32_t kStackNet = 6144;

const char* const kNvsNamespace = "boneyard";

// --- HAL implementations --------------------------------------------------------------------------

class EspClock : public IClock {
 public:
  uint64_t now_ms() override { return static_cast<uint64_t>(esp_timer_get_time()) / 1000u; }
};

// DRV8833: per motor, IN1 PWM + IN2 low = forward, IN1 low + IN2 PWM = reverse, both high =
// brake. drive() and stop() share one priority-inheritance mutex, so a stop() can never be
// interleaved with half of a drive() (which could leave one wheel running). unit_core
// re-checks its stop flags after every drive(), so a drive() that lands after a stop() is
// stopped again at once.
class Drv8833Motor : public IMotor {
 public:
  bool begin() {
    lock_ = xSemaphoreCreateMutex();
    if (lock_ == nullptr) return false;
    ledc_timer_config_t timer = {};
    timer.speed_mode = LEDC_LOW_SPEED_MODE;
    timer.duty_resolution = LEDC_TIMER_10_BIT;
    timer.timer_num = LEDC_TIMER_0;
    timer.freq_hz = BY_MOTOR_PWM_HZ;
    timer.clk_cfg = LEDC_AUTO_CLK;
    if (ledc_timer_config(&timer) != ESP_OK) return false;
    const int pins[4] = {BY_PIN_MOTOR_L_IN1, BY_PIN_MOTOR_L_IN2, BY_PIN_MOTOR_R_IN1,
                         BY_PIN_MOTOR_R_IN2};
    for (int i = 0; i < 4; ++i) {
      ledc_channel_config_t ch = {};
      ch.gpio_num = pins[i];
      ch.speed_mode = LEDC_LOW_SPEED_MODE;
      ch.channel = static_cast<ledc_channel_t>(LEDC_CHANNEL_0 + i);
      ch.intr_type = LEDC_INTR_DISABLE;
      ch.timer_sel = LEDC_TIMER_0;
      ch.duty = kFullDuty;  // brake from the first instant
      ch.hpoint = 0;
      if (ledc_channel_config(&ch) != ESP_OK) return false;
    }
    stop();
    return true;
  }

  void drive(int16_t left, int16_t right) override {
    if (lock_ == nullptr) return;
    xSemaphoreTake(lock_, portMAX_DELAY);
    set_wheel(0, BY_MOTOR_L_INVERT ? -left : left);
    set_wheel(1, BY_MOTOR_R_INVERT ? -right : right);
    xSemaphoreGive(lock_);
  }

  void stop() override {
    if (lock_ == nullptr) return;
    xSemaphoreTake(lock_, portMAX_DELAY);
    for (int i = 0; i < 4; ++i) write(i, kFullDuty);  // brake: position held
    xSemaphoreGive(lock_);
  }

 private:
  static constexpr uint32_t kFullDuty = 1u << 10;  // 100 % at 10-bit resolution

  static void write(int channel, uint32_t duty) {
    const auto ch = static_cast<ledc_channel_t>(LEDC_CHANNEL_0 + channel);
    ledc_set_duty(LEDC_LOW_SPEED_MODE, ch, duty);
    ledc_update_duty(LEDC_LOW_SPEED_MODE, ch);
  }

  static void set_wheel(int wheel, int32_t per_mille) {
    if (per_mille > 1000) per_mille = 1000;
    if (per_mille < -1000) per_mille = -1000;
    const int in1 = wheel * 2;
    const int in2 = in1 + 1;
    if (per_mille == 0) {
      write(in1, kFullDuty);
      write(in2, kFullDuty);
      return;
    }
    const uint32_t duty =
        static_cast<uint32_t>(per_mille < 0 ? -per_mille : per_mille) * kFullDuty / 1000u;
    write(in1, per_mille > 0 ? duty : 0);
    write(in2, per_mille > 0 ? 0 : duty);
  }

  SemaphoreHandle_t lock_ = nullptr;
};

// VL53L0X in back-to-back continuous mode, read without blocking: the data-ready bit is
// polled and the range is read only when a new sample is ready (read only by the reflex task).
class Vl53l0xTof : public ITof {
 public:
  bool begin() {
    Wire.begin(BY_PIN_TOF_SDA, BY_PIN_TOF_SCL);
    Wire.setClock(BY_TOF_I2C_HZ);
    Wire.setTimeOut(kTofI2cTimeoutMs);  // a hung bus must not stall the reflex tick
    dev_.setTimeout(kTofI2cTimeoutMs);
    if (!dev_.init()) return false;
    if (!dev_.setMeasurementTimingBudget(kTofBudgetUs)) return false;
    dev_.startContinuous(0);
    ok_ = true;
    return true;
  }
  bool ok() const { return ok_; }

  TofSample read() override {
    TofSample s;
    if (!ok_) {
      s.kind = TofSample::Kind::Error;  // no sensor: unit_core faults a moving Unit (7.9)
      return s;
    }
    const uint8_t irq = dev_.readReg(VL53L0X::RESULT_INTERRUPT_STATUS);
    if (dev_.last_status != 0) {
      s.kind = TofSample::Kind::Error;
      return s;
    }
    if ((irq & 0x07) == 0) {
      s.kind = TofSample::Kind::NoData;  // next sample not ready yet
      return s;
    }
    const uint16_t mm = dev_.readRangeContinuousMillimeters();  // ready: returns at once
    if (dev_.timeoutOccurred() || dev_.last_status != 0 || mm == 65535) {
      s.kind = TofSample::Kind::Error;
      return s;
    }
    // Out-of-range readings (about 8190 mm) mean no target: a valid, clear sample.
    s.kind = TofSample::Kind::Valid;
    s.distance_mm = mm;
    return s;
  }

 private:
  VL53L0X dev_;
  bool ok_ = false;
};

constexpr uint8_t kLinePins[] = {BY_LINE_PINS};
constexpr size_t kLineCount = sizeof kLinePins / sizeof kLinePins[0];
static_assert(kLineCount >= 2 && kLineCount <= 8, "2..8 IR line sensors");

// IR line array on ADC1, read only by the motion task (which also owns the battery ADC read).
class IrLine : public ILine {
 public:
  LineSample read() override {
    bool on[kLineCount];
    for (size_t i = 0; i < kLineCount; ++i) {
      const int raw = analogRead(kLinePins[i]);
      on[i] = BY_LINE_ACTIVE_HIGH ? raw > BY_LINE_THRESHOLD : raw < BY_LINE_THRESHOLD;
    }
    return line_sample_from(on, kLineCount, default_intersection_min(kLineCount));
  }
};

class GpioLeds : public ILeds {
 public:
  void begin() {
    pinMode(BY_PIN_HAZARD_LED, OUTPUT);
    pinMode(BY_PIN_AUX_LED, OUTPUT);
    set_hazard(false);
    set_aux(false);
  }
  void set_hazard(bool on) override { digitalWrite(BY_PIN_HAZARD_LED, on ? HIGH : LOW); }
  void set_aux(bool on) override { digitalWrite(BY_PIN_AUX_LED, on ? HIGH : LOW); }
};

// NVS adapter for the provisioning keys.
class NvsStore : public IKeyValueStore {
 public:
  bool get(const char* key, char* out, size_t cap) override {
    Preferences p;
    if (!p.begin(kNvsNamespace, true)) return false;  // namespace absent: nothing provisioned
    bool ok = false;
    if (p.isKey(key)) ok = p.getString(key, out, cap) > 0;
    p.end();
    return ok;
  }
  bool put(const char* key, const char* value) override {
    Preferences p;
    if (!p.begin(kNvsNamespace, false)) return false;
    const bool ok = p.putString(key, value) > 0;
    p.end();
    return ok;
  }
  bool erase_all() override {
    Preferences p;
    if (!p.begin(kNvsNamespace, false)) return false;
    const bool ok = p.clear();
    p.end();
    return ok;
  }
};

// --- globals --------------------------------------------------------------------------------------

EspClock g_clock;
Drv8833Motor g_motor;
Vl53l0xTof g_tof;
IrLine g_line;
GpioLeds g_leds;
Outbox g_outbox(g_clock);
NvsStore g_nvs;

Provisioning g_prov;
bool g_provisioned = false;
UnitCore* g_core = nullptr;

TaskHandle_t g_net_task = nullptr;
esp_mqtt_client_handle_t g_mqtt = nullptr;
bool g_mqtt_started = false;  // net task only
uint64_t g_mqtt_last_start_ms = 0;

char g_client_id[8] = {0};  // "unit1" / "unit2": MQTT client id and broker username
char g_cmd_topic[contract::kMaxTopicLen + 1] = {0};
char g_event_topic[contract::kMaxTopicLen + 1] = {0};
char g_lwt[256] = {0};
size_t g_lwt_len = 0;

std::mutex g_link_mutex;
std::atomic<bool> g_wifi_up{false};
std::atomic<bool> g_mqtt_up{false};
std::atomic<uint32_t> g_reflex_max_us{0};
std::atomic<uint32_t> g_cmd_max_us{0};

void record_max(std::atomic<uint32_t>& slot, int64_t value_us) {
  const uint32_t v = value_us < 0 ? 0u : static_cast<uint32_t>(value_us);
  uint32_t cur = slot.load();
  while (v > cur && !slot.compare_exchange_weak(cur, v)) {
  }
}

void notify_net(void* = nullptr) {
  if (g_net_task != nullptr) xTaskNotifyGive(g_net_task);
}

// The Unit is connected only while both Wi-Fi and the MQTT session are up. A Wi-Fi drop starts
// unit_core's 2 s MQTT-loss timer (7.6) without waiting for the MQTT keepalive to expire.
void update_link() {
  std::lock_guard<std::mutex> lock(g_link_mutex);
  const bool up = g_wifi_up.load() && g_mqtt_up.load();
  g_outbox.set_connected(up);
  if (g_core != nullptr) g_core->set_connected(up);
  if (up) notify_net();
}

// --- MQTT -----------------------------------------------------------------------------------------

// Received payload reassembly (a payload near 4,096 bytes can arrive in two fragments).
char g_rx_topic[contract::kMaxTopicLen + 1] = {0};
char g_rx_buf[contract::kMaxPayloadBytes + 1] = {0};
size_t g_rx_total = 0;
bool g_rx_drop = true;
int64_t g_rx_start_us = 0;

void on_mqtt_data(esp_mqtt_event_handle_t e) {
  if (e->current_data_offset == 0) {
    g_rx_start_us = esp_timer_get_time();
    g_rx_drop = e->topic == nullptr || e->topic_len <= 0 ||
                e->topic_len > static_cast<int>(contract::kMaxTopicLen) ||
                e->total_data_len < 0 ||
                e->total_data_len > static_cast<int>(contract::kMaxPayloadBytes);
    // A payload over 4,096 bytes fails the contract size rule before its command id is read,
    // so dropping it here matches unit_core (no CMD_REJECTED).
    if (g_rx_drop) return;
    memcpy(g_rx_topic, e->topic, static_cast<size_t>(e->topic_len));
    g_rx_topic[e->topic_len] = '\0';
    g_rx_total = static_cast<size_t>(e->total_data_len);
  }
  if (g_rx_drop || e->data_len < 0) return;
  const size_t offset = static_cast<size_t>(e->current_data_offset);
  const size_t len = static_cast<size_t>(e->data_len);
  if (offset + len > g_rx_total) {
    g_rx_drop = true;
    return;
  }
  memcpy(g_rx_buf + offset, e->data, len);
  if (offset + len < g_rx_total) return;
  g_rx_buf[g_rx_total] = '\0';
  g_rx_drop = true;
  // Parse and dispatch here, in the receive callback. HALT goes straight to unit_core.halt(),
  // which stops the motors before taking any lock (7.14).
  g_core->handle_message(g_rx_topic, g_rx_buf, g_rx_total);
  record_max(g_cmd_max_us, esp_timer_get_time() - g_rx_start_us);
}

void mqtt_event(void*, esp_event_base_t, int32_t event_id, void* event_data) {
  auto e = static_cast<esp_mqtt_event_handle_t>(event_data);
  switch (static_cast<esp_mqtt_event_id_t>(event_id)) {
    case MQTT_EVENT_CONNECTED:
#if ESP_IDF_VERSION >= ESP_IDF_VERSION_VAL(5, 1, 0)
      esp_mqtt_client_subscribe_single(g_mqtt, g_cmd_topic, 1);
#else
      esp_mqtt_client_subscribe(g_mqtt, g_cmd_topic, 1);
#endif
      g_mqtt_up.store(true);
      update_link();
      Serial.println("[net] MQTT connected");
      break;
    case MQTT_EVENT_DISCONNECTED:
      g_mqtt_up.store(false);
      update_link();
      Serial.println("[net] MQTT disconnected");
      break;
    case MQTT_EVENT_PUBLISHED:
      g_outbox.on_acked(e->msg_id);
      break;
    case MQTT_EVENT_DATA:
      on_mqtt_data(e);
      break;
    case MQTT_EVENT_ERROR:
      Serial.println("[net] MQTT error");
      break;
    default:
      break;
  }
}

bool start_mqtt() {
  esp_mqtt_client_config_t cfg = {};
#if ESP_IDF_VERSION_MAJOR >= 5
  cfg.broker.address.uri = g_prov.mqtt_uri;
  cfg.credentials.client_id = g_client_id;
  cfg.credentials.username = g_client_id;
  cfg.credentials.authentication.password = g_prov.mqtt_pass;
  cfg.session.last_will.topic = g_event_topic;  // STATUS_OFFLINE, QoS 1 (2.10)
  cfg.session.last_will.msg = g_lwt;
  cfg.session.last_will.msg_len = static_cast<int>(g_lwt_len);
  cfg.session.last_will.qos = 1;
  cfg.session.last_will.retain = 0;
  cfg.session.keepalive = kMqttKeepaliveS;
  cfg.network.reconnect_timeout_ms = kMqttReconnectMs;
  cfg.network.timeout_ms = kMqttNetworkTimeoutMs;
  cfg.buffer.size = kMqttBufferBytes;
  cfg.buffer.out_size = kMqttBufferBytes;
  cfg.task.priority = kPrioMqtt;
  cfg.task.stack_size = kMqttTaskStack;
#else
  cfg.uri = g_prov.mqtt_uri;
  cfg.client_id = g_client_id;
  cfg.username = g_client_id;
  cfg.password = g_prov.mqtt_pass;
  cfg.lwt_topic = g_event_topic;  // STATUS_OFFLINE, QoS 1 (2.10)
  cfg.lwt_msg = g_lwt;
  cfg.lwt_msg_len = static_cast<int>(g_lwt_len);
  cfg.lwt_qos = 1;
  cfg.lwt_retain = 0;
  cfg.keepalive = kMqttKeepaliveS;
  cfg.reconnect_timeout_ms = kMqttReconnectMs;
  cfg.network_timeout_ms = kMqttNetworkTimeoutMs;
  cfg.buffer_size = kMqttBufferBytes;
  cfg.out_buffer_size = kMqttBufferBytes;
  cfg.task_prio = kPrioMqtt;
  cfg.task_stack = kMqttTaskStack;
#endif
  g_mqtt = esp_mqtt_client_init(&cfg);
  if (g_mqtt == nullptr) return false;
  if (esp_mqtt_client_register_event(g_mqtt, MQTT_EVENT_ANY, mqtt_event, nullptr) != ESP_OK ||
      esp_mqtt_client_start(g_mqtt) != ESP_OK) {
    esp_mqtt_client_destroy(g_mqtt);
    g_mqtt = nullptr;
    return false;
  }
  return true;
}

void on_wifi_event(arduino_event_id_t event) {
  switch (event) {
    case ARDUINO_EVENT_WIFI_STA_GOT_IP:
      g_wifi_up.store(true);
      update_link();
      notify_net();  // starts the MQTT client the first time
      break;
    case ARDUINO_EVENT_WIFI_STA_DISCONNECTED:
    case ARDUINO_EVENT_WIFI_STA_LOST_IP:
      g_wifi_up.store(false);
      update_link();
      break;
    default:
      break;
  }
}

// --- tasks ----------------------------------------------------------------------------------------

void reflex_task(void*) {
  TickType_t last = xTaskGetTickCount();
  for (;;) {
    const int64_t t0 = esp_timer_get_time();
    g_core->reflex_tick();
    record_max(g_reflex_max_us, esp_timer_get_time() - t0);
    vTaskDelayUntil(&last, pdMS_TO_TICKS(kReflexPeriodMs));
  }
}

uint8_t read_battery_pct() {
  uint32_t sum = 0;
  constexpr int kSamples = 8;
  for (int i = 0; i < kSamples; ++i) sum += analogReadMilliVolts(BY_PIN_BATTERY);
  const uint32_t pack_mv = sum / kSamples * BY_BATT_DIVIDER_X1000 / 1000u;
  return battery_pct_from_mv(pack_mv, BY_BATT_EMPTY_MV, BY_BATT_FULL_MV);
}

void motion_task(void*) {
  TickType_t last = xTaskGetTickCount();
  uint64_t last_battery_ms = 0;
  for (;;) {
    g_core->motion_tick();
    const uint64_t now = g_clock.now_ms();
    if (last_battery_ms == 0 || now - last_battery_ms >= kBatteryPeriodMs) {
      last_battery_ms = now;
      g_core->set_battery_pct(read_battery_pct());
    }
    vTaskDelayUntil(&last, pdMS_TO_TICKS(kMotionPeriodMs));
  }
}

OutboxMessage g_tx;  // net task only

void net_task(void*) {
  for (;;) {
    ulTaskNotifyTake(pdTRUE, pdMS_TO_TICKS(kNetWakeMs));
    const uint64_t now = g_clock.now_ms();
    if (!g_mqtt_started && g_wifi_up.load() &&
        (g_mqtt_last_start_ms == 0 || now - g_mqtt_last_start_ms >= kMqttStartRetryMs)) {
      g_mqtt_last_start_ms = now;
      g_mqtt_started = start_mqtt();
      if (!g_mqtt_started) Serial.println("[net] MQTT client start failed, retrying");
    }
    g_core->net_tick();  // telemetry once per second while connected (7.7)
    g_outbox.expire();   // QoS 1 messages are held at most 10 min
    if (g_mqtt == nullptr) continue;
    // In FIFO (sequence) order. Stops at the first refusal and retries on the next wake.
    while (g_outbox.peek_pending(g_tx)) {
      const int msg_id = esp_mqtt_client_publish(g_mqtt, g_tx.topic, g_tx.payload,
                                                 static_cast<int>(g_tx.length), g_tx.qos, 0);
      if (msg_id < 0) break;
      g_outbox.mark_sent(g_tx.token, msg_id);
    }
  }
}

// --- serial provisioning console ------------------------------------------------------------------

const char* status_name(contract::UnitStatus s) { return contract::to_string(s); }

void console_show() {
  char value[kSettingValueMax + 1];
  for (const char* key : kProvisioningKeys) {
    const bool present = g_nvs.get(key, value, sizeof value);
    if (is_secret_key(key)) {
      Serial.printf("  %-10s %s\n", key, present ? "<set>" : "<unset>");
    } else {
      Serial.printf("  %-10s %s\n", key, present ? value : "<unset>");
    }
  }
}

void console_status() {
  Serial.printf("  provisioned %s\n", g_provisioned ? "yes" : "no");
  if (!g_provisioned || g_core == nullptr) return;
  const Snapshot s = g_core->snapshot();
  Serial.printf("  unit %s  wifi %s  mqtt %s  tof %s\n", g_client_id,
                g_wifi_up.load() ? "up" : "down", g_mqtt_up.load() ? "up" : "down",
                g_tof.ok() ? "ok" : "FAILED");
  Serial.printf("  status %s%s  node %s  edge %s  fl %s%u  battery %u%%  seq %u\n",
                status_name(s.status), s.holding ? " (hold)" : "", contract::to_string(s.node),
                s.edge_id[0] ? s.edge_id : "-", s.flight_level.present ? "" : "null ",
                s.flight_level.present ? s.flight_level.ft : 0u, s.battery_pct,
                static_cast<unsigned>(s.seq));
  Serial.printf("  outbox held %u pending %u dropped %u\n", static_cast<unsigned>(g_outbox.size()),
                static_cast<unsigned>(g_outbox.pending()),
                static_cast<unsigned>(g_outbox.dropped()));
  Serial.printf("  max reflex tick %u us, max command handling %u us\n",
                static_cast<unsigned>(g_reflex_max_us.load()),
                static_cast<unsigned>(g_cmd_max_us.load()));
}

// NVS writes pause flash access on both cores, which would stall the reflex task. They are
// refused unless the Unit is stopped at a Node (or not running yet).
bool nvs_write_allowed() {
  if (g_core == nullptr) return true;
  const Snapshot s = g_core->snapshot();
  return s.status != contract::UnitStatus::Moving && s.edge_id[0] == '\0';
}

void console_handle(char* line) {
  const ConsoleCommand c = parse_console_line(line);
  if ((c.verb == ConsoleVerb::Set || c.verb == ConsoleVerb::Erase) && !nvs_write_allowed()) {
    Serial.println("error: stop the Unit at a Node before changing provisioning");
    return;
  }
  switch (c.verb) {
    case ConsoleVerb::Empty:
      return;
    case ConsoleVerb::Show:
      console_show();
      return;
    case ConsoleVerb::Status:
      console_status();
      return;
    case ConsoleVerb::Erase:
      Serial.println(g_nvs.erase_all() ? "ok erased (reboot to apply)" : "error: NVS erase failed");
      return;
    case ConsoleVerb::Reboot:
      Serial.println("rebooting");
      Serial.flush();
      g_motor.stop();
      ESP.restart();
      return;
    case ConsoleVerb::Set:
      if (c.key == nullptr || c.value == nullptr) {
        Serial.println("error: usage: set <key> <value>");
      } else if (!is_provisioning_key(c.key)) {
        Serial.printf("error: unknown key %s\n", c.key);
      } else if (!validate_setting(c.key, c.value)) {
        Serial.printf("error: invalid value for %s\n", c.key);  // the value is never echoed
      } else if (!g_nvs.put(c.key, c.value)) {
        Serial.printf("error: NVS write failed for %s\n", c.key);
      } else {
        Serial.printf("ok %s (reboot to apply)\n", c.key);
      }
      return;
    case ConsoleVerb::Unknown:
    default:
      Serial.println("commands: show | set <key> <value> | erase | status | reboot");
      return;
  }
}

char g_console_line[192];
size_t g_console_len = 0;
bool g_console_overflow = false;

void console_poll() {
  while (Serial.available() > 0) {
    const int ch = Serial.read();
    if (ch < 0) break;
    if (ch == '\r' || ch == '\n') {
      if (g_console_overflow) {
        Serial.println("error: line too long");
      } else if (g_console_len > 0) {
        g_console_line[g_console_len] = '\0';
        console_handle(g_console_line);
      }
      g_console_len = 0;
      g_console_overflow = false;
    } else if (g_console_len + 1 < sizeof g_console_line) {
      g_console_line[g_console_len++] = static_cast<char>(ch);
    } else {
      g_console_overflow = true;
    }
  }
}

bool format_topics_and_will(contract::UnitId unit) {
  if (!contract::format_unit_topic(unit, contract::TopicKind::UnitCmd, g_cmd_topic,
                                   sizeof g_cmd_topic) ||
      !contract::format_unit_topic(unit, contract::TopicKind::Event, g_event_topic,
                                   sizeof g_event_topic)) {
    return false;
  }
  // Last Will: STATUS_OFFLINE with null seq and ts (2.10).
  return contract::build_status_offline(unit, true, g_lwt, sizeof g_lwt, g_lwt_len).ok();
}

}  // namespace

// --- Arduino entry points -------------------------------------------------------------------------

void setup() {
  Serial.begin(115200);
  // Propulsion stopped and LEDs off before anything else.
  const bool motor_ok = g_motor.begin();
  g_leds.begin();
  Serial.println();
  Serial.println("BONE-YARD Unit_Firmware");
  if (!motor_ok) Serial.println("[boot] motor driver init failed");

  const ProvisioningResult r = load_provisioning(g_nvs, g_prov);
  if (!r.ok) {
    // No network and no motion until provisioned; the console stays available.
    Serial.printf("[boot] not provisioned: %s %s. Use `set <key> <value>`, then `reboot`.\n",
                  r.missing ? "missing" : "invalid", r.key);
    return;
  }
  strncpy(g_client_id, contract::to_string(g_prov.unit_id), sizeof g_client_id - 1);
  if (!format_topics_and_will(g_prov.unit_id)) {
    Serial.println("[boot] could not build topics or the Last Will");
    return;
  }

  UnitConfig cfg;
  cfg.unit_id = g_prov.unit_id;
  cfg.home_node = g_prov.home_node;
  cfg.home_heading = g_prov.home_heading;
  static const Hal hal{g_motor, g_tof, g_line, g_leds, g_clock, g_outbox};
  g_core = new UnitCore(cfg, hal);

  if (!g_tof.begin()) {
    Serial.println("[boot] VL53L0X init failed: a moving Unit will fault (ToF error)");
  }
  g_core->begin();  // IDLE at the Home_Node, stopped, null Flight_Level
  g_provisioned = true;
  Serial.printf("[boot] %s home %s\n", g_client_id, contract::to_string(g_prov.home_node));

  xTaskCreatePinnedToCore(net_task, "net", kStackNet, nullptr, kPrioNet, &g_net_task, kCoreNet);
  g_outbox.set_notify(notify_net, nullptr);
  xTaskCreatePinnedToCore(reflex_task, "reflex", kStackReflex, nullptr, kPrioReflex, nullptr,
                          kCoreRealtime);
  xTaskCreatePinnedToCore(motion_task, "motion", kStackMotion, nullptr, kPrioMotion, nullptr,
                          kCoreRealtime);

  WiFi.persistent(false);  // credentials stay only in the boneyard NVS namespace
  WiFi.mode(WIFI_STA);
  WiFi.setSleep(false);    // modem sleep would add receive latency to HALT
  WiFi.setAutoReconnect(true);
  WiFi.onEvent(on_wifi_event);
  WiFi.begin(g_prov.wifi_ssid, g_prov.wifi_pass);
}

void loop() {
  console_poll();
  if (!g_provisioned) {
    // Unprovisioned: hazard LED blinks at 1 Hz, motors braked.
    g_leds.set_hazard((millis() / 500) % 2 == 0);
  }
  delay(10);
}
