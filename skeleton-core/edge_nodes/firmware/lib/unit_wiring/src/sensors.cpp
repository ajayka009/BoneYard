// Sensor conversions for the Unit board. See sensors.h.
#include "sensors.h"

namespace boneyard {
namespace unit {

LineSample line_sample_from(const bool* on_line, size_t count, size_t intersection_min) {
  LineSample s;
  if (on_line == nullptr || count < 2 || count > 8) return s;
  int32_t sum = 0;
  size_t active = 0;
  for (size_t i = 0; i < count; ++i) {
    if (!on_line[i]) continue;
    sum += -100 + static_cast<int32_t>(200 * i / (count - 1));
    ++active;
  }
  if (active == 0) return s;
  s.detected = true;
  s.intersection = active >= intersection_min;
  s.offset = static_cast<int8_t>(sum / static_cast<int32_t>(active));
  return s;
}

size_t default_intersection_min(size_t count) { return count >= 4 ? count - 1 : count; }

uint8_t battery_pct_from_mv(uint32_t pack_mv, uint32_t empty_mv, uint32_t full_mv) {
  if (full_mv <= empty_mv || pack_mv <= empty_mv) return 0;
  if (pack_mv >= full_mv) return 100;
  return static_cast<uint8_t>((pack_mv - empty_mv) * 100u / (full_mv - empty_mv));
}

}  // namespace unit
}  // namespace boneyard
