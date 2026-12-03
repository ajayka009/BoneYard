// Ordered outbound queue between unit_core and esp-mqtt (task 14.3, Requirements 7.4, 7.7).
//
// Why it exists: unit_core calls IPublisher::publish() with its core lock held, and the esp-mqtt
// receive callback (which runs with the esp-mqtt API lock held) calls unit_core.halt(), which
// takes the core lock. Calling the esp-mqtt publish API from publish() would take the two
// locks in the opposite order and could deadlock. The Outbox breaks the cycle: publish() only
// copies the message into a fixed slot under a short internal lock, and the `net` task hands
// slots to the MQTT client holding no other lock.
//
// Rules:
//   - One FIFO for telemetry and events, so messages leave in sequence-number order (7.7). The
//     Core_Engine discards a message whose seq is not above the last one applied, so a
//     telemetry message must never overtake an older held event.
//   - QoS 0 (telemetry) is accepted only while connected; a QoS 0 message still queued when the
//     link drops is discarded.
//   - QoS 1 (events, including FAULT_OBSTACLE and HALTED) is accepted while disconnected and
//     held until the connection is available (7.4). After hand-off it stays "in flight" until
//     esp-mqtt reports the PUBACK (MQTT_EVENT_PUBLISHED). If the link drops first, it goes back
//     to pending and is sent again after reconnect. A resend can duplicate a message the broker
//     already has; the Core_Engine drops the duplicate by its seq.
//   - The net task hands messages over only while connected, in FIFO order, with
//     esp_mqtt_client_publish() (sent at once; QoS 1 stays in the esp-mqtt outbox for
//     retransmission until PUBACK). esp_mqtt_client_enqueue() is not used for hand-off because
//     the esp-mqtt task sends one queued message per loop iteration and its loop can wait up to
//     1 s in poll, which would back up 1 Hz telemetry plus events. Holding while disconnected,
//     the purpose of enqueue in the design (7.4), is done here instead.
//   - Any message older than the expiry (10 min) is dropped, pending or in flight. This is the
//     firmware's own retention and does not depend on the esp-mqtt Kconfig
//     CONFIG_MQTT_OUTBOX_EXPIRED_TIMEOUT_MS, which the prebuilt Arduino framework fixes.
//
// Hardware-free (C++17, std::mutex) so the native Unity tests can run it.

#pragma once

#include <stddef.h>
#include <stdint.h>

#include <mutex>

#include "contract.h"
#include "unit_hal.h"

namespace boneyard {
namespace unit {

constexpr uint32_t kOutboxExpiryMs = 10u * 60u * 1000u;  // 10 min
constexpr size_t kOutboxSlots = 24;
// Largest event or telemetry payload unit_core produces is well under 512 bytes (a HALTED with
// a 64-character command id is about 220). A larger payload is refused (publish() -> false).
constexpr size_t kOutboxPayloadMax = 512;

struct OutboxMessage {
  uint32_t token = 0;  // identifies the slot for mark_sent()
  uint8_t qos = 0;
  char topic[contract::kMaxTopicLen + 1] = {0};
  char payload[kOutboxPayloadMax + 1] = {0};
  size_t length = 0;
};

class Outbox : public IPublisher {
 public:
  using NotifyFn = void (*)(void* arg);

  explicit Outbox(IClock& clock, uint32_t expiry_ms = kOutboxExpiryMs);
  Outbox(const Outbox&) = delete;
  Outbox& operator=(const Outbox&) = delete;

  // Called (outside the internal lock) after every accepted message, to wake the net task.
  void set_notify(NotifyFn fn, void* arg);

  // IPublisher. False: QoS 0 while disconnected, QoS above 1, topic or payload too long, or
  // no free slot.
  bool publish(const char* topic, const char* payload, size_t length, uint8_t qos) override;

  // Link state. Going down discards queued QoS 0 messages and returns in-flight QoS 1 messages
  // to pending.
  void set_connected(bool connected);
  bool connected();

  // Copies the oldest message not yet handed to the MQTT client. False when there is none or
  // the link is down.
  bool peek_pending(OutboxMessage& out);
  // The MQTT client accepted the message `token` and returned `msg_id`. QoS 0 messages are
  // done; QoS 1 messages wait for on_acked(msg_id).
  void mark_sent(uint32_t token, int msg_id);
  // PUBACK for `msg_id` (MQTT_EVENT_PUBLISHED). A PUBACK that arrives between the client call
  // and mark_sent() is remembered and applied by mark_sent(); other unknown ids are ignored.
  void on_acked(int msg_id);
  // Drops messages older than the expiry. Returns the number dropped.
  size_t expire();

  size_t size();      // messages held (pending + in flight)
  size_t pending();   // messages not yet handed to the client
  uint32_t dropped(); // messages discarded by expiry or by a link drop (QoS 0)

 private:
  enum class State : uint8_t { Free, Pending, InFlight };
  struct Slot {
    State state = State::Free;
    uint8_t qos = 0;
    uint32_t token = 0;
    int msg_id = -1;
    uint64_t created_ms = 0;
    char topic[contract::kMaxTopicLen + 1] = {0};
    char payload[kOutboxPayloadMax + 1] = {0};
    size_t length = 0;
  };

  Slot& at(size_t i) { return slots_[(head_ + i) % kOutboxSlots]; }
  void release_locked(Slot& s);
  void compact_locked();

  IClock& clock_;
  uint32_t expiry_ms_;
  NotifyFn notify_ = nullptr;
  void* notify_arg_ = nullptr;

  std::mutex mutex_;
  Slot slots_[kOutboxSlots];
  size_t head_ = 0;   // oldest used slot
  size_t count_ = 0;  // used slots from head_, including released holes not yet compacted
  uint32_t next_token_ = 1;
  bool connected_ = false;
  uint32_t dropped_ = 0;
  // PUBACK ids that matched no in-flight slot (see on_acked), oldest overwritten first.
  static constexpr size_t kEarlyAcks = 8;
  int early_acks_[kEarlyAcks] = {-1, -1, -1, -1, -1, -1, -1, -1};
  size_t early_ack_next_ = 0;
};

}  // namespace unit
}  // namespace boneyard
