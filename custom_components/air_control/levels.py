"""Thresholds and timings as data, each with its source.

Health limits come from Health Canada / Environment Canada, the WHO, the EU and Germany's UBA (and WorkSafeBC for
workplace CO2 limits); the US EPA is deliberately not used. The WHO/EU PM2.5 values are 24-hour averages: here they
are band edges for a purifier's speed (matching the dashboard colours), not minute-level health requirements.
Nothing in this module reads the clock or touches Home Assistant.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import time


@dataclass(frozen=True)
class Level:
    value: float
    unit: str
    source: str
    ref: str = ""  # short source code stored in log entries (the dashboard card words it): WHO, EU, WHO-IT3, AQHI+


# --- purifier speed ladder (PM2.5, µg/m³, 1-minute readings) ---
PM25_MEDIUM = Level(15, "µg/m³", "WHO 2021 air quality guideline, 24-hour", "WHO")
PM25_HIGH = Level(25, "µg/m³", "EU Directive 2024/2881 daily limit (= WHO interim target 4)", "EU")
PM25_TURBO = Level(37.5, "µg/m³", "WHO 2021 interim target 3, 24-hour", "WHO-IT3")
PM25_AUTO = Level(10, "µg/m³", "release point: hysteresis below the Medium band")

# --- push alerts (PM2.5 rolling 1-hour mean; Canada AQHI+ = ceil(PM2.5 / 10)) ---
PM25_ALERT_HIGH = Level(60, "µg/m³ (1-hour mean)", "Canada AQHI+ 7-10 'high risk'", "AQHI+")
PM25_ALERT_VERY_HIGH = Level(100, "µg/m³ (1-hour mean)", "Canada AQHI+ 10+ 'very high risk'", "AQHI+")

# --- CO2 alerts (ppm) ---
CO2_UNHEALTHY = Level(2000, "ppm", "UBA indoor guide value: hygienically unacceptable", "UBA")
CO2_DANGER = Level(5000, "ppm", "WorkSafeBC 8-hour exposure limit", "WorkSafeBC")
CO2_EMERGENCY = Level(15000, "ppm", "WorkSafeBC 15-minute exposure limit", "WorkSafeBC")

# --- smell in a dark room (Winix Auto drops to its sleep airflow in the dark, whatever its odor sensor says) ---
# Sensirion VOC index is relative: 100 = the sensor's 24 h average; Sensirion's purifier example starts cleaning at 150.
VOC_ENTER = Level(150, "VOC index", "Sensirion VOC index: purifier example 'start cleaning' (relative to the 24 h average)", "VOC")
VOC_EXIT = Level(120, "VOC index", "release point: hysteresis below the enter level", "")


@dataclass(frozen=True)
class Config:
    """Everything the rules depend on; the integration's options can override any field."""

    medium: Level = PM25_MEDIUM
    high: Level = PM25_HIGH
    turbo: Level = PM25_TURBO
    auto: Level = PM25_AUTO
    # a higher band must hold this long before raising (filters single-sample blips)
    raise_after_s: float = 60
    # step down one speed after the reading has been below the current speed's exit for
    # hold = time spent at that speed before it cleared, clamped to [hold_min_s, hold_max_s]
    hold_min_s: float = 120
    hold_max_s: float = 600
    # back to Winix Auto only when outdoor PM2.5 is below the gate (or unknown / stale)
    outdoor_gate_day: Level = PM25_MEDIUM
    outdoor_gate_bedroom_night: Level = PM25_TURBO
    outdoor_stale_s: float = 30 * 60
    # a room sensor older than this counts as offline -> Winix Auto
    sensor_stale_s: float = 10 * 60
    # bedrooms are quiet at night: High is capped to Medium (Turbo stays allowed for spikes)
    night: tuple[time, time] = (time(22, 0), time(7, 0))
    # smell in a dark room (rooms where it's turned on): Medium while VOC >= voc_enter or Winix odor >= Fair, until VOC < voc_exit
    # and Winix odor is Good. "Dark" = the purifier's own light sensor at or below dark_max (lit ~25-30, dark 1-3).
    voc_enter: Level = VOC_ENTER
    voc_exit: Level = VOC_EXIT
    dark_max: float = 10
    # an observed speed that differs from ours is a person's choice only after our command had time to land
    command_settle_s: float = 120
    # a purifier switched off is turned back on after this long
    fan_off_s: float = 30
    # extra Levels the rules don't use but the UI may cite
    notes: tuple[str, ...] = field(default_factory=tuple)


DEFAULT = Config()
