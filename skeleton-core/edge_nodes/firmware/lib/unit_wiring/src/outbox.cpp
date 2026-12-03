// Ordered outbound queue between unit_core and esp-mqtt. See outbox.h for the rules.
#include "outbox.h"

#include <string.h>

namespace boneyard {
namespace unit {

Outbox::Outbox(IClock& clock, uint32_t expiry_ms) : clock_(clock), expiry_ms_(expiry_ms) {}

void Outbox::set_notify(NotifyFn fn, void* arg) {
  std::lock_guard<std::mutex> lock(mutex_);
  notify_ = fn;
  notify_arg_ = arg;
}

bool Outbox::publish(const char* topic, const char* payload, size_t length, uint8_t qos) {
  if (topic == nullptr || payload == nullptr || qos > 1) return false;
  const size_t topic_len = strlen(topic);
  if (topic_len == 0 || topic_len > contract::kMaxTopicLen || length > kOutboxPayloadMax) {
    return false;
  }
  NotifyFn fn = nullptr;
  void* arg = nullptr;
  {
    std::lock_guard<std::mutex> lock(mutex_);
    if (qos == 0 && !connected_) return false;  // telemetry is never queued while down
    compact_locked();
    if (count_ >= kOutboxSlots) return false;
    Slot& s = at(count_);
    s.state = State::Pending;
    s.qos = qos;
    s.token = next_token_++;
    if (next_token_ == 0) next_token_ = 1;
    s.msg_id = -1;
    s.created_ms = clock_.now_ms();
    memcpy(s.topic, topic, topic_len);
    s.topic[topic_len] = '\0';
    memcpy(s.payload, payload, length);
    s.payload[length] = '\0';
    s.length = length;
    ++count_;
    fn = notify_;
    arg = notify_arg_;
  }
  if (fn != nullptr) fn(arg);
  return true;
}

void Outbox::set_connected(bool connected) {
  std::lock_guard<std::mutex> lock(mutex_);
  connected_ = connected;
  if (connected) return;
  for (int& id : early_acks_) id = -1;  // no PUBACK can arrive for the closed session
  for (size_t i = 0; i < count_; ++i) {
    Slot& s = at(i);
    if (s.state == State::Free) continue;
    if (s.qos == 0) {
      release_locked(s);
      ++dropped_;
    } else if (s.state == State::InFlight) {
      s.state = State::Pending;  // resend after reconnect
      s.msg_id = -1;
    }
  }
  compact_locked();
}

bool Outbox::connected() {
  std::lock_guard<std::mutex> lock(mutex_);
  return connected_;
}

bool Outbox::peek_pending(OutboxMessage& out) {
  std::lock_guard<std::mutex> lock(mutex_);
  if (!connected_) return false;
  for (size_t i = 0; i < count_; ++i) {
    Slot& s = at(i);
    if (s.state != State::Pending) continue;
    out.token = s.token;
    out.qos = s.qos;
    memcpy(out.topic, s.topic, sizeof out.topic);
    memcpy(out.payload, s.payload, s.length + 1);
    out.length = s.length;
    return true;
  }
  return false;
}

void Outbox::mark_sent(uint32_t token, int msg_id) {
  std::lock_guard<std::mutex> lock(mutex_);
  for (size_t i = 0; i < count_; ++i) {
    Slot& s = at(i);
    if (s.state != State::Pending || s.token != token) continue;
    bool acked_early = false;
    if (s.qos != 0 && msg_id > 0) {
      for (int& id : early_acks_) {
        if (id == msg_id) {
          id = -1;
          acked_early = true;
          break;
        }
      }
    }
    if (s.qos == 0 || acked_early) {
      release_locked(s);
    } else {
      s.state = State::InFlight;
      s.msg_id = msg_id;
    }
    break;
  }
  compact_locked();
}

void Outbox::on_acked(int msg_id) {
  if (msg_id <= 0) return;
  std::lock_guard<std::mutex> lock(mutex_);
  bool matched = false;
  for (size_t i = 0; i < count_; ++i) {
    Slot& s = at(i);
    if (s.state == State::InFlight && s.msg_id == msg_id) {
      release_locked(s);
      matched = true;
      break;
    }
  }
  if (!matched) {
    early_acks_[early_ack_next_] = msg_id;
    early_ack_next_ = (early_ack_next_ + 1) % kEarlyAcks;
  }
  compact_locked();
}

size_t Outbox::expire() {
  std::lock_guard<std::mutex> lock(mutex_);
  const uint64_t now = clock_.now_ms();
  size_t n = 0;
  for (size_t i = 0; i < count_; ++i) {
    Slot& s = at(i);
    if (s.state == State::Free) continue;
    if (now - s.created_ms > expiry_ms_) {
      release_locked(s);
      ++n;
    }
  }
  dropped_ += static_cast<uint32_t>(n);
  compact_locked();
  return n;
}

size_t Outbox::size() {
  std::lock_guard<std::mutex> lock(mutex_);
  size_t n = 0;
  for (size_t i = 0; i < count_; ++i) {
    if (at(i).state != State::Free) ++n;
  }
  return n;
}

size_t Outbox::pending() {
  std::lock_guard<std::mutex> lock(mutex_);
  size_t n = 0;
  for (size_t i = 0; i < count_; ++i) {
    if (at(i).state == State::Pending) ++n;
  }
  return n;
}

uint32_t Outbox::dropped() {
  std::lock_guard<std::mutex> lock(mutex_);
  return dropped_;
}

void Outbox::release_locked(Slot& s) {
  s.state = State::Free;
  s.msg_id = -1;
  s.length = 0;
}

void Outbox::compact_locked() {
  while (count_ > 0 && at(0).state == State::Free) {
    head_ = (head_ + 1) % kOutboxSlots;
    --count_;
  }
}

}  // namespace unit
}  // namespace boneyard
