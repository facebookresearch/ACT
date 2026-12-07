# Copyright (c) Meta Platforms, Inc. and affiliates.
# All rights reserved.
#
# This source code is licensed under the license found in the
# LICENSE file in the root directory of this source tree.

import contextlib
import csv
import io
import os
import tempfile

import pandas as pd
from act.core.act_model import ACTModel, VIRTUAL_POWER_DEVICE
from act.core.bom import BOM
from act.core.carbon import SourceType
from act.core.models.ci_model import CIModel
from act.core.utils.load_yaml_with_macros import load_yaml_with_macros
from act.core.utils.units import g, kg, kWh, W, year
from act.scripts.hourly_operational_carbon import (
    compare,
    HourlyCI,
    integrate,
    main,
    PowerTrace,
)
from act.tests.base_test_case import BaseTestCase

T0 = pd.Timestamp("2024-05-10T00:00:00Z")


def _times(n, start=T0, minutes=60):
    return [start + pd.Timedelta(minutes=minutes * i) for i in range(n)]


def _hourly_ci(values, start=T0, minutes=60):
    return HourlyCI.from_series(_times(len(values), start, minutes), values)


class HourlyOperationalCarbonTests(BaseTestCase):
    """Tests over the hourly operational carbon example script"""

    def _sample(self, name):
        return f"{self.test_dir}/../assets/examples/hourly_operational_carbon/{name}"

    def _run(self, *args):
        """Run the command line and return the rows it writes, or its error text"""
        stderr = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "table.csv")
            try:
                with contextlib.redirect_stderr(stderr):
                    main([*args, "-o", out])
            except SystemExit:
                return stderr.getvalue()
            with open(out) as handle:
                return list(csv.DictReader(handle))

    def test_act_fixed_matches_act_model(self):
        """The ACT fixed column equals ACTModel's operational carbon"""
        ci = _hourly_ci([100.0, 200.0, 300.0])
        result = compare(
            PowerTrace.constant(ci, 500.0), ci, "usa", 2024, 3 * year, None
        )

        file = f"{self.test_dir}/../boms/tests/empty.yaml"
        act = ACTModel(out_dir=self.out_dir, test=True)
        act.get_carbon(
            bom=BOM(**load_yaml_with_macros(file), file=file),
            op_power=500 * W,
            op_ci="usa",
            op_year=2024,
            life_cycle=3 * year,
        )
        expected = act.results.carbon_by_device[VIRTUAL_POWER_DEVICE].partial(
            SourceType.OPERATION
        )
        got = result.lifetime(result.act_ci)
        self.assertAlmostEqual(got.to(g).m / expected.to(g).m, 1.0, places=12)

    def test_constant_power_and_partial_hours(self):
        """Constant power, and a trace that covers part of the grid series"""
        ci = _hourly_ci([100.0, 300.0, 200.0, 400.0])
        result = compare(PowerTrace.constant(ci, 1000.0), ci, max_gap_s=None)
        self.assertAlmostEqual(result.window_mean_ci.m, 250.0, places=9)
        self.assertAlmostEqual(result.effective_ci.m, 250.0, places=9)
        self.assertAlmostEqual(result.energy.to(kWh).m, 4.0, places=9)

        # a 1.5 h trace that starts half way through the first of three hours
        start = T0 + pd.Timedelta(minutes=30)
        trace = PowerTrace.from_series(_times(4, start, minutes=30), [500.0] * 4)
        ci = _hourly_ci([100.0, 300.0, 200.0])
        result = compare(trace, ci, life_cycle=1 * year, max_gap_s=None)
        # (0.5 h x 100 + 1 h x 300) / 1.5 h
        self.assertAlmostEqual(result.window_mean_ci.m, 700.0 / 3, places=9)
        self.assertAlmostEqual(result.effective_ci.m, 700.0 / 3, places=9)
        self.assertAlmostEqual(result.duration.to("hour").m, 1.5, places=12)
        # 0.75 kWh x 700/3 g/kWh = 0.175 kg per window, 8766 / 1.5 windows a year
        self.assertAlmostEqual(
            result.lifetime(result.effective_ci).m, 0.175 * 8766 / 1.5, places=9
        )

    def test_hand_computed_ramp(self):
        """Power ramps 0 to 2000 W over two hours with 100 then 300 g/kWh"""
        trace = PowerTrace.from_series([T0, T0 + pd.Timedelta(hours=2)], [0.0, 2000.0])
        energy_j, carbon_g, duration_s = integrate(
            trace, _hourly_ci([100.0, 300.0]), None
        )
        # hour 1: mean 500 W -> 0.5 kWh -> 50 g; hour 2: mean 1500 W -> 1.5 kWh -> 450 g
        self.assertAlmostEqual(energy_j / 3.6e6, 2.0, places=12)
        self.assertAlmostEqual(carbon_g, 500.0, places=9)
        self.assertEqual(duration_s, 7200.0)

        ci = _hourly_ci([100.0, 300.0])
        result = compare(trace, ci, life_cycle=1 * year, max_gap_s=None)
        self.assertAlmostEqual(result.window_mean_ci.m, 200.0, places=9)
        self.assertAlmostEqual(result.effective_ci.m, 250.0, places=9)
        # one year is 8766 hours, so 4383 copies of the two-hour window
        self.assertAlmostEqual(result.lifetime(result.effective_ci).m, 2191.5, places=9)

    def test_interval_means(self):
        """Mean power per interval applies to the whole interval"""
        ci = _hourly_ci([100.0, 300.0, 200.0])
        trace = PowerTrace.from_intervals(_times(3), [0.0, 1000.0, 0.0])
        energy_j, carbon_g, duration_s = integrate(trace, ci)
        self.assertAlmostEqual(energy_j / 3.6e6, 1.0, places=12)
        self.assertAlmostEqual(carbon_g, 300.0, places=9)
        self.assertEqual(duration_s, 3 * 3600.0)
        self.assertAlmostEqual(compare(trace, ci).window_mean_ci.m, 200.0, places=9)

        # half-hour power against hourly intensity: 0.5 kWh at 100 and 0.5 kWh at 300
        trace = PowerTrace.from_intervals(
            _times(4, minutes=30), [1000.0, 0.0, 0.0, 1000.0]
        )
        _, carbon_g, _ = integrate(trace, _hourly_ci([100.0, 300.0]))
        self.assertAlmostEqual(carbon_g, 200.0, places=9)

        # hourly power against half-hour intensity: 1.5 kWh in hour 1, 3 kWh in hour 2
        trace = PowerTrace.from_intervals(_times(2), [3000.0, 6000.0])
        ci = _hourly_ci([100.0, 200.0, 300.0, 400.0], minutes=30)
        _, carbon_g, _ = integrate(trace, ci)
        self.assertAlmostEqual(carbon_g, 1.5 * 100 + 1.5 * 200 + 3 * 300 + 3 * 400)

    def test_utc_offsets(self):
        """UTC and local time across a daylight saving change give the same answer"""
        utc = ["2024-03-10T07:15:00Z", "2024-03-10T07:45:00Z", "2024-03-10T08:30:00Z"]
        local = [
            "2024-03-10T01:15:00-06:00",
            "2024-03-10T01:45:00.000-06:00",
            "2024-03-10T03:30:00-05:00",
        ]
        ci = _hourly_ci([200.0, 400.0], start=pd.Timestamp("2024-03-10T07:00:00Z"))
        a = integrate(PowerTrace.from_series(utc, [300.0, 500.0, 400.0]), ci)
        b = integrate(PowerTrace.from_series(local, [300.0, 500.0, 400.0]), ci)
        self.assertEqual(a, b)

    def test_input_errors(self):
        """Ambiguous, incomplete or invalid inputs raise clear errors"""
        ci = _hourly_ci([100.0, 200.0, 300.0])
        with self.assertRaisesRegex(ValueError, "UTC offset"):
            PowerTrace.from_series(
                ["2024-05-10T00:00:00Z", "2024-05-10T01:00:00"], [1.0, 1.0]
            )
        with self.assertRaisesRegex(ValueError, "missing timestamp"):
            PowerTrace.from_series(["2024-05-10T00:00:00Z", None], [1.0, 1.0])
        with self.assertRaisesRegex(ValueError, "strictly increasing"):
            PowerTrace.from_series([T0, T0], [1.0, 1.0])
        with self.assertRaisesRegex(ValueError, "non-negative"):
            PowerTrace.from_series(_times(2), [1.0, -1.0])
        with self.assertRaisesRegex(ValueError, "finite"):
            PowerTrace.from_series(_times(2), [1.0, float("nan")])
        with self.assertRaisesRegex(ValueError, "one power value per timestamp"):
            PowerTrace.from_series(_times(3), [1.0, 1.0])
        with self.assertRaisesRegex(ValueError, "missing intervals"):
            HourlyCI.from_series(
                [T0, T0 + pd.Timedelta(hours=1), T0 + pd.Timedelta(hours=3)], [1.0] * 3
            )
        with self.assertRaisesRegex(ValueError, "missing intervals"):
            PowerTrace.from_intervals(_times(3), [1.0, 1.0])
        with self.assertRaisesRegex(ValueError, "cover the whole power trace"):
            integrate(PowerTrace.from_series(_times(5), [1.0] * 5), ci)
        with self.assertRaisesRegex(ValueError, "gap of 2 h"):
            integrate(
                PowerTrace.from_series([T0, T0 + pd.Timedelta(hours=2)], [1.0, 1.0]), ci
            )
        # a gap equal to the limit is allowed
        energy_j, _, _ = integrate(PowerTrace.from_series(_times(3), [1.0] * 3), ci)
        self.assertAlmostEqual(energy_j, 2 * 3600.0)
        with self.assertRaisesRegex(ValueError, "no energy"):
            compare(PowerTrace.constant(ci, 0.0), ci)
        for life_cycle in (0 * year, float("inf") * year):
            with self.assertRaisesRegex(ValueError, "life cycle must be positive"):
                compare(PowerTrace.constant(ci, 1.0), ci, life_cycle=life_cycle)

    def test_sample_week(self):
        """The sample week reproduces the fixed vs hourly comparison for an H100"""
        power = pd.read_csv(self._sample("h100_llm_serving_2024-05-12_week.csv"))
        grids = pd.read_csv(self._sample("eia930_2024-05-12_week.csv"))
        trace = PowerTrace.from_intervals(power["interval_start"], power["power_w"])
        expected = {  # kg over the week: window mean, hourly
            "ERCOT": (26.325, 26.256),
            "CAISO": (10.066, 10.092),
            "PJM": (23.254, 23.272),
            "BPA": (2.036, 2.063),
        }
        for grid, (window_kg, hourly_kg) in expected.items():
            ci = HourlyCI.from_series(grids["interval_start"], grids[grid])
            result = compare(trace, ci, op_year=2024)
            self.assertAlmostEqual(result.energy.m, 76.997, places=3)
            self.assertAlmostEqual(result.duration.to("hour").m, 168.0, places=12)
            self.assertAlmostEqual(
                result.window(result.window_mean_ci).m, window_kg, places=3
            )
            self.assertAlmostEqual(
                result.window(result.effective_ci).m, hourly_kg, places=3
            )

    def test_command_line(self):
        """The script runs from the command line and writes its table"""
        ci_csv = self._sample("eia930_2024-05-12_week.csv")
        args = ["--ci-csv", ci_csv, "--ci-column", "CAISO", "--op-year", "2024"]
        rows = self._run(
            *args, "--power-csv", self._sample("h100_llm_serving_2024-05-12_week.csv")
        )
        self.assertEqual(rows[0]["method"], "ACT fixed (usa 2024)")
        self.assertEqual([r["window_kg"] for r in rows[1:]], ["10.0659", "10.0924"])
        self.assertEqual([r["vs_hourly_pct"] for r in rows[1:]], ["-0.26", "+0.00"])
        # the ACT row follows ACT's own data: its 2024 value x 76.997 kWh
        act_kg = (CIModel().get_ci("usa", year=2024) * 76.997 * kWh).to(kg).m
        self.assertAlmostEqual(float(rows[0]["window_kg"]), act_kg, places=3)
        self.assertAlmostEqual(
            float(rows[0]["vs_hourly_pct"]), 100 * (act_kg / 10.0924 - 1), places=1
        )
        # the default life cycle is ACT's two years: 2 x 8766 / 168 weeks
        self.assertAlmostEqual(
            float(rows[2]["life_cycle_kg"]), 10.0924 * 2 * 8766 / 168, places=1
        )

        rows = self._run(*args, "--op-power", "458.3", "W", "--life-cycle", "3 year")
        self.assertEqual(rows[1]["life_cycle_kg"], rows[2]["life_cycle_kg"])
        expected_kg = (CIModel().get_ci("usa", year=2024) * 458.3 * W * 3 * year).to(kg)
        self.assertAlmostEqual(float(rows[0]["life_cycle_kg"]), expected_kg.m, places=1)

        with tempfile.TemporaryDirectory() as tmp:
            power_csv = os.path.join(tmp, "power.csv")
            samples = _times(2, pd.Timestamp("2024-05-12T00:00:00Z"), minutes=120)
            pd.DataFrame({"timestamp": samples, "power_w": [100.0, 100.0]}).to_csv(
                power_csv, index=False
            )
            error = self._run(*args, "--power-csv", power_csv)
            self.assertIn("gap of 2 h", error)
            rows = self._run(*args, "--power-csv", power_csv, "--max-gap", "3", "hour")
            self.assertEqual(len(rows), 3)

        error = self._run(*args, "--op-power", "458.3")
        self.assertIn("needs a value with units", error)
        error = self._run(*args, "--op-power", "-450 W")
        self.assertIn("non-negative", error)
        error = self._run(*args, "--op-power", "1 W", "--life-cycle", "0 year")
        self.assertIn("life cycle must be positive", error)
        error = self._run(*args, "--op-power", "1 W", "--max-gap", "0 hour")
        self.assertIn("--max-gap must be positive", error)
        rows = self._run(*args, "--op-power", "1 W", "--op-ci", "coal")
        self.assertEqual(rows[0]["method"], "ACT fixed (coal)")
