#!/usr/bin/env python3
# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

"""
Hourly Operational Carbon Example

ACT's operational model multiplies one average power by one yearly carbon
intensity. This script compares that with hourly grid data for one device:

  ACT fixed     ACT's yearly intensity for --op-ci and --op-year x the energy.
                This equals ACT's result with op_power set to the mean power
                and a duty cycle of 1.
  window mean   the time-weighted mean of the hourly series x the energy. This
                needs only the device's average power.
  hourly        hourly power x hourly intensity, summed over the window

The gap between ACT fixed and window mean comes from the grid data: the region,
the season and how each source counts emissions. ACT's yearly values (Ember)
are lifecycle CO2e, while EIA-930, for example, counts CO2 from burning fuel.
The gap between window mean and hourly comes from when the load runs. Window
results are scaled to --life-cycle by assuming the window repeats.

Power comes from --power-csv or a constant --op-power. The CSV has a power_w
column and either a timestamp column, for instantaneous samples joined by
straight lines, or an interval_start column, for the mean power of each
fixed-step interval (such as an hourly log). The carbon-intensity CSV
(--ci-csv) has an interval_start column and a g/kWh column on a fixed step.
Timestamps are ISO 8601 with a UTC offset. Some sources label each hour by its
end (EIA-930 does), so shift those back one step first. Needs pandas 2.0 or
later.

A sample week of EIA-930 data for four US grids and the modelled power of an
H100 serving an LLM are in assets/examples/hourly_operational_carbon:

  python scripts/hourly_operational_carbon.py --op-year 2024 \\
      --ci-csv assets/examples/hourly_operational_carbon/eia930_2024-05-12_week.csv \\
      --ci-column CAISO --power-csv \\
      assets/examples/hourly_operational_carbon/h100_llm_serving_2024-05-12_week.csv
"""

import argparse
import csv
import logging
from dataclasses import dataclass

import numpy as np
import pandas as pd
import pint
from act.core.common import DEFAULT_LIFE_CYCLE, DEFAULT_OP_YEAR
from act.core.models.ci_model import CIModel, DEFAULT_OP_LOCATION
from act.core.utils.logger import log, setup_logger
from act.core.utils.units import g, J, kg, kWh, s, units, W, year

NS_PER_S = 1_000_000_000
# a time of day followed by Z or an offset such as -05:00, -0500 or -05
ENDS_WITH_OFFSET = r"\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?\s*(?:Z|[+-]\d{2}(?::?\d{2})?)$"


def to_utc_ns(timestamps, what):
    """Parse ISO 8601 timestamps with a UTC offset into int64 UTC nanoseconds."""
    values = pd.Series(timestamps)
    if values.isna().any():
        raise ValueError(f"{what} has a missing timestamp.")
    # check every value, because pandas 2 reads a value with no offset as UTC
    # when other values have one
    if isinstance(values.dtype, pd.DatetimeTZDtype):
        aware = True
    elif pd.api.types.infer_dtype(values, skipna=False) == "string":
        aware = values.str.strip().str.contains(ENDS_WITH_OFFSET).all()
    else:
        aware = all(getattr(v, "tzinfo", None) is not None for v in values)
    if not aware:
        raise ValueError(
            f"{what} timestamps must all include a UTC offset, for example "
            "'2024-05-10T00:00:00Z' or '2024-05-10T00:00:00-05:00'."
        )
    # utc=True also accepts an offset that changes inside the series, such as
    # local time across a daylight saving change
    parsed = pd.to_datetime(values, utc=True, format="ISO8601")
    ns = pd.DatetimeIndex(parsed).as_unit("ns").asi8
    if len(ns) < 2 or np.any(np.diff(ns) <= 0):
        raise ValueError(f"{what} needs two or more strictly increasing timestamps.")
    return ns


def time_range(start_ns, end_ns):
    start, end = pd.to_datetime([start_ns, end_ns], utc=True)
    return f"{start:%Y-%m-%dT%H:%M:%SZ} to {end:%Y-%m-%dT%H:%M:%SZ}"


def as_array(values, unit, what):
    """Return finite, non-negative magnitudes, converting a pint Quantity to unit."""
    if isinstance(values, pint.Quantity):
        values = values.to(unit).m
    values = np.asarray(values, dtype=float)
    if not np.all(np.isfinite(values)) or np.any(values < 0):
        raise ValueError(f"{what} values must be finite and non-negative.")
    return values


def fixed_step(start_ns, n_values, what):
    """Return the step of a series with one value per interval and no gaps."""
    steps = np.diff(start_ns)
    if n_values != len(start_ns) or np.any(steps != steps[0]):
        raise ValueError(
            f"{what} needs one value per interval and a fixed step with no "
            "missing intervals."
        )
    return int(steps[0])


@dataclass
class HourlyCI:
    """Carbon intensity for each interval of a fixed step, usually one hour."""

    start_ns: np.ndarray
    g_per_kwh: np.ndarray
    step_ns: int

    @classmethod
    def from_series(cls, interval_starts, intensity):
        what = "Carbon-intensity series"
        start_ns = to_utc_ns(interval_starts, what)
        values = as_array(intensity, g / kWh, what)
        return cls(start_ns, values, fixed_step(start_ns, len(values), what))

    @property
    def end_ns(self):
        return int(self.start_ns[-1]) + self.step_ns


@dataclass
class PowerTrace:
    """Device power over time.

    By default the samples are joined by straight lines. With steps=True each
    value applies until the next time, and the last time marks the end.
    """

    times_ns: np.ndarray
    watts: np.ndarray
    steps: bool = False

    @classmethod
    def from_series(cls, timestamps, power):
        """Instantaneous power samples."""
        times_ns = to_utc_ns(timestamps, "Power trace")
        watts = as_array(power, W, "Power trace")
        if len(watts) != len(times_ns):
            raise ValueError("Power trace needs one power value per timestamp.")
        return cls(times_ns, watts)

    @classmethod
    def from_intervals(cls, interval_starts, power):
        """Mean power of each interval of a fixed step."""
        start_ns = to_utc_ns(interval_starts, "Power trace")
        watts = as_array(power, W, "Power trace")
        step_ns = fixed_step(start_ns, len(watts), "Power trace")
        return cls(np.append(start_ns, start_ns[-1] + step_ns), watts, steps=True)

    @classmethod
    def constant(cls, ci, power):
        """Constant power over the whole carbon-intensity series."""
        watts = as_array(power, W, "Power").reshape(1)
        times_ns = np.array([ci.start_ns[0], ci.end_ns], dtype=np.int64)
        return cls(times_ns, watts, steps=True)


@dataclass
class Comparison:
    """Operational carbon three ways, over the window and over the life cycle."""

    duration: pint.Quantity
    energy: pint.Quantity
    act_ci: pint.Quantity
    window_mean_ci: pint.Quantity
    effective_ci: pint.Quantity
    life_cycle: pint.Quantity

    def window(self, ci):
        return (ci * self.energy).to(kg)

    def lifetime(self, ci):
        return (self.window(ci) * (self.life_cycle / self.duration)).to(kg)


def integrate(power, ci, max_gap_s=3600.0):
    """Return the energy in joules, carbon in grams and duration in seconds.

    Exact for power that is linear between samples, or constant within each
    step, and carbon intensity that is constant within each interval. max_gap_s
    limits the time between samples. It does not apply to stepped power.
    """
    t = power.times_ns
    if t[0] < ci.start_ns[0] or t[-1] > ci.end_ns:
        raise ValueError(
            f"The carbon-intensity series ({time_range(ci.start_ns[0], ci.end_ns)}) "
            f"must cover the whole power trace ({time_range(t[0], t[-1])})."
        )
    gap_s = np.max(np.diff(t)) / NS_PER_S
    if not power.steps and max_gap_s is not None and gap_s > max_gap_s:
        raise ValueError(
            f"Power trace has a gap of {gap_s / 3600:.4g} h, over the limit of "
            f"{max_gap_s / 3600:.4g} h. Fill it or raise --max-gap."
        )
    # split the trace at every carbon-intensity boundary inside it
    inner = ci.start_ns[(ci.start_ns > t[0]) & (ci.start_ns < t[-1])]
    edges = np.union1d(t, inner)
    dt = np.diff(edges) / NS_PER_S
    if power.steps:
        step = np.searchsorted(t, edges[:-1], side="right") - 1
        energy_j = power.watts[step] * dt
    else:
        rel = (edges - t[0]) / NS_PER_S
        p = np.interp(rel, (t - t[0]) / NS_PER_S, power.watts)
        energy_j = 0.5 * (p[:-1] + p[1:]) * dt
    interval = (edges[:-1] - ci.start_ns[0]) // ci.step_ns
    carbon_g = energy_j * ci.g_per_kwh[interval] / 3.6e6
    duration_s = (t[-1] - t[0]) / NS_PER_S
    return float(energy_j.sum()), float(carbon_g.sum()), float(duration_s)


def compare(
    power,
    ci,
    op_ci=DEFAULT_OP_LOCATION,
    op_year=DEFAULT_OP_YEAR,
    life_cycle=DEFAULT_LIFE_CYCLE,
    max_gap_s=3600.0,
):
    """Compare ACT's fixed intensity with the hourly series for one power trace."""
    if not (life_cycle.m > 0 and np.isfinite(life_cycle.m)):
        raise ValueError("The life cycle must be positive and finite.")
    energy_j, carbon_g, duration_s = integrate(power, ci, max_gap_s)
    if energy_j == 0:
        raise ValueError("The power trace uses no energy.")
    # weight each interval by how long it overlaps the trace
    t0, t1 = power.times_ns[0], power.times_ns[-1]
    ends = np.minimum(ci.start_ns + ci.step_ns, t1)
    overlap = np.clip(ends - np.maximum(ci.start_ns, t0), 0, None)
    return Comparison(
        duration=duration_s * s,
        energy=(energy_j * J).to(kWh),
        act_ci=CIModel().get_ci(op_ci, year=op_year).to(g / kWh),
        window_mean_ci=float(np.average(ci.g_per_kwh, weights=overlap)) * g / kWh,
        effective_ci=(carbon_g * g / (energy_j * J)).to(g / kWh),
        life_cycle=life_cycle,
    )


def report(result, op_ci, op_year):
    """Log the comparison table and return its rows."""
    # energy sources such as coal have one value for every year
    label = op_ci if op_ci.lower() in CIModel().sources else f"{op_ci} {op_year}"
    methods = [
        (f"ACT fixed ({label})", result.act_ci),
        ("Window mean of hourly series", result.window_mean_ci),
        ("Hourly power x hourly intensity", result.effective_ci),
    ]
    hourly = result.lifetime(result.effective_ci).m
    log.info(
        f"Window: {result.duration.to('hour').m:.1f} h, {result.energy.m:.3f} kWh, "
        f"mean power {(result.energy / result.duration).to(W).m:.1f} W"
    )
    header = (
        f"{'Method':<34} {'g/kWh':>8} {'window kg':>11} {'life-cycle kg':>15} "
        f"{'vs hourly':>10}"
    )
    log.info(header)
    log.info("=" * len(header))
    rows = []
    for name, ci_value in methods:
        life_kg = result.lifetime(ci_value).m
        # nan when the hourly result is zero, as on an all-zero series
        delta = 100 * (life_kg / hourly - 1) if hourly > 0 else float("nan")
        rows.append([name, ci_value.m, result.window(ci_value).m, life_kg, delta])
        log.info(
            f"{name:<34} {ci_value.m:>8.1f} {result.window(ci_value).m:>11.3f} "
            f"{life_kg:>15.1f} {delta:>+9.1f}%"
        )
    log.info("=" * len(header))
    log.info("Difference from hourly, in percentage points:")
    split = [
        ("grid data (ACT fixed vs window mean)", rows[0][4] - rows[1][4]),
        ("load timing (window mean vs hourly)", rows[1][4]),
    ]
    for name, points in split:
        log.info(f"  {name:<36} {points:+8.1f}")
    return rows


def quantity(parser, flag, words, unit, example):
    """Parse a value with units, such as ["3", "year"], as ACT's own CLI does."""
    try:
        return units(" ".join(words)).to(unit)
    except (pint.errors.PintError, AttributeError, TypeError, ValueError):
        parser.error(f"{flag} needs a value with units, for example {example}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--ci-csv", required=True, help="Carbon-intensity CSV on a fixed step"
    )
    parser.add_argument(
        "--ci-column",
        default="g_per_kwh",
        help="Intensity column in g/kWh (default: %(default)s)",
    )
    parser.add_argument(
        "--ci-time-column",
        default="interval_start",
        help="Interval start column (default: %(default)s)",
    )
    power = parser.add_mutually_exclusive_group(required=True)
    power.add_argument(
        "--power-csv",
        help="Power CSV with power_w and either timestamp (samples) or "
        "interval_start (interval means)",
    )
    power.add_argument(
        "--op-power", nargs="+", help="Constant device power, for example 450 W"
    )
    parser.add_argument(
        "--op-ci",
        default=DEFAULT_OP_LOCATION,
        help="ACT region or energy source for the fixed value (default: %(default)s)",
    )
    parser.add_argument(
        "--op-year",
        type=int,
        default=DEFAULT_OP_YEAR,
        help="Year for the fixed value (default: %(default)s)",
    )
    parser.add_argument(
        "--life-cycle",
        nargs="+",
        default=[f"{DEFAULT_LIFE_CYCLE.to(year).m:g}", "year"],
        help="Device life cycle, for example 3 year (default: ACT's "
        f"{DEFAULT_LIFE_CYCLE.to(year).m:g} year)",
    )
    parser.add_argument(
        "--max-gap",
        nargs="+",
        default=["1", "hour"],
        help="Longest time allowed between power samples (default: 1 hour)",
    )
    parser.add_argument("-o", "--output", help="Optional CSV file for the table")
    parser.add_argument(
        "-l",
        "--loglevel",
        default="info",
        choices=["debug", "info", "warning", "error"],
        help="Log level (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    setup_logger(loglevel=getattr(logging, args.loglevel.upper()))
    life_cycle = quantity(parser, "--life-cycle", args.life_cycle, year, "3 year")
    max_gap = quantity(parser, "--max-gap", args.max_gap, s, "2 hour")
    if not max_gap.m > 0:
        parser.error("--max-gap must be positive.")

    try:
        df = pd.read_csv(args.ci_csv, usecols=[args.ci_time_column, args.ci_column])
        ci = HourlyCI.from_series(df[args.ci_time_column], df[args.ci_column])
        if args.power_csv:
            trace = pd.read_csv(args.power_csv)
            if "power_w" in trace and "interval_start" in trace:
                power_trace = PowerTrace.from_intervals(
                    trace["interval_start"], trace["power_w"]
                )
            elif "power_w" in trace and "timestamp" in trace:
                power_trace = PowerTrace.from_series(
                    trace["timestamp"], trace["power_w"]
                )
            else:
                parser.error(
                    "--power-csv needs a power_w column and a timestamp or "
                    "interval_start column."
                )
        else:
            op_power = quantity(parser, "--op-power", args.op_power, W, "450 W")
            power_trace = PowerTrace.constant(ci, op_power)
        result = compare(
            power_trace, ci, args.op_ci, args.op_year, life_cycle, max_gap.m
        )
    except (OSError, ValueError) as error:
        parser.error(str(error))
    rows = report(result, args.op_ci, args.op_year)

    if args.output:
        with open(args.output, "w", newline="") as handle:
            writer = csv.writer(handle)
            writer.writerow(
                ["method", "g_per_kwh", "window_kg", "life_cycle_kg", "vs_hourly_pct"]
            )
            for name, ci_value, window_kg, life_kg, delta in rows:
                writer.writerow(
                    [
                        name,
                        f"{ci_value:.2f}",
                        f"{window_kg:.4f}",
                        f"{life_kg:.2f}",
                        f"{delta:+.2f}",
                    ]
                )
        log.info(f"Results saved to: {args.output}")


if __name__ == "__main__":
    main()
