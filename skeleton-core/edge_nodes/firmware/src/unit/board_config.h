// Unit board wiring (ESP32 DevKit). Every value can be overridden with a build flag, for
// example `build_flags = -DBY_PIN_TOF_SDA=17`. Nothing here is app-specific: one binary serves
// both apps and both roles (7.13); the role follows only from the generic command fields.
//
// Default board:
//   - DRV8833 dual H-bridge, two LEDC PWM inputs per motor (IN1/IN2). Both inputs high = brake.
//   - 5 analog IR line sensors (TCRT5000 style) on ADC1 pins (ADC2 is unusable with Wi-Fi).
//   - VL53L0X ToF on I2C.
//   - Hazard LED(s) and AUX pattern LED on digital outputs.
//   - Battery pack through a resistor divider on an ADC1 pin.

#pragma once

// --- motors (DRV8833) ------------------------------------------------------------------------
#ifndef BY_PIN_MOTOR_L_IN1
#define BY_PIN_MOTOR_L_IN1 16
#endif
#ifndef BY_PIN_MOTOR_L_IN2
#define BY_PIN_MOTOR_L_IN2 17
#endif
#ifndef BY_PIN_MOTOR_R_IN1
#define BY_PIN_MOTOR_R_IN1 18
#endif
#ifndef BY_PIN_MOTOR_R_IN2
#define BY_PIN_MOTOR_R_IN2 19
#endif
#ifndef BY_MOTOR_L_INVERT
#define BY_MOTOR_L_INVERT 0
#endif
#ifndef BY_MOTOR_R_INVERT
#define BY_MOTOR_R_INVERT 1  // mirrored mounting
#endif
#ifndef BY_MOTOR_PWM_HZ
#define BY_MOTOR_PWM_HZ 20000
#endif

// --- IR line array, left to right ------------------------------------------------------------
#ifndef BY_LINE_PINS
#define BY_LINE_PINS 36, 39, 34, 35, 32
#endif
#ifndef BY_LINE_THRESHOLD
#define BY_LINE_THRESHOLD 2000  // raw 12-bit ADC count
#endif
#ifndef BY_LINE_ACTIVE_HIGH
#define BY_LINE_ACTIVE_HIGH 1  // 1: reading above the threshold means "on the line"
#endif

// --- VL53L0X -----------------------------------------------------------------------------------
#ifndef BY_PIN_TOF_SDA
#define BY_PIN_TOF_SDA 21
#endif
#ifndef BY_PIN_TOF_SCL
#define BY_PIN_TOF_SCL 22
#endif
#ifndef BY_TOF_I2C_HZ
#define BY_TOF_I2C_HZ 400000
#endif

// --- LEDs ----------------------------------------------------------------------------------------
#ifndef BY_PIN_HAZARD_LED
#define BY_PIN_HAZARD_LED 25
#endif
#ifndef BY_PIN_AUX_LED
#define BY_PIN_AUX_LED 26
#endif

// --- battery -------------------------------------------------------------------------------------
#ifndef BY_PIN_BATTERY
#define BY_PIN_BATTERY 33
#endif
#ifndef BY_BATT_DIVIDER_X1000
#define BY_BATT_DIVIDER_X1000 3000  // pack voltage = ADC voltage * 3.000 (2S LiPo)
#endif
#ifndef BY_BATT_EMPTY_MV
#define BY_BATT_EMPTY_MV 6600
#endif
#ifndef BY_BATT_FULL_MV
#define BY_BATT_FULL_MV 8400
#endif
