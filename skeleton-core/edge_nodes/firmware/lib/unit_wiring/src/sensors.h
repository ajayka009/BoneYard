// Sensor conversions for the Unit board (task 14.3). Hardware-free so they can be tested on
// the host; the ESP32 reads the raw values in src/unit/main.cpp.

#pragma once

#include <stddef.h>
#include <stdint.h>

#include "unit_hal.h"

namespace boneyard {
namespace unit {

// IR line array, left to right. `on_line[i]` is true when sensor i sees the track. The line
// offset is the mean position of the active sensors on a -100 (far left) .. 100 (far right)
// scale. An intersection (the cross line of a Grid Node) is reported when at least
// `intersection_min` sensors are active. `count` must be 2..8.
LineSample line_sample_from(const bool* on_line, size_t count, size_t intersection_min);

// Default intersection threshold: all but one sensor of a 4- or 5-sensor array, every sensor
// of a 2- or 3-sensor array.
size_t default_intersection_min(size_t count);

// Battery percentage 0..100, linear between the empty and full pack voltages.
uint8_t battery_pct_from_mv(uint32_t pack_mv, uint32_t empty_mv, uint32_t full_mv);

}  // namespace unit
}  // namespace boneyard
