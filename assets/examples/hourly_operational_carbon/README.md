# Sample data for scripts/hourly_operational_carbon.py

One week, 2024-05-12T00:00Z to 2024-05-19T00:00Z.

## eia930_2024-05-12_week.csv

Hourly consumption-based CO2 intensity in g/kWh for four US balancing authorities: ERCOT, CAISO, PJM and BPA. Each row starts an hour (`interval_start`, UTC).

- **Source:** U.S. Energy Information Administration, Hourly Electric Grid Monitor (EIA-930), https://www.eia.gov/electricity/gridmonitor/. The per-balancing-authority files (`https://www.eia.gov/electricity/gridmonitor/knownissues/xls/<BA>.xlsx`, where `<BA>` is ERCO, CISO, PJM or BPAT) were downloaded on 2026-11-13. EIA updates these files, so a later download may differ slightly. EIA data is in the public domain.
- **Units:** the column "CO2 Emissions Intensity for Consumed Electricity" (lb/kWh) times 453.59237 gives g/kWh.
- **Accounting:** these values are CO2 from burning fuel. ACT's yearly values come from Ember and are lifecycle CO2e (Ember's methodology: https://files.ember-energy.org/public-downloads/ember_electricity_data_methodology.pdf), so they are higher for the same grid, most of all where hydro, nuclear, wind or solar supply much of the power.
- **Time:** EIA labels each hour by its end, so every timestamp was moved back one hour to mark the start of the interval.
- **Missing hours:** CAISO has no consumption-based value for 24 hours, 2024-05-17T07:00Z to 2024-05-18T06:00Z. Those hours use the generation-based intensity times 1.1177, which is the week's median ratio of consumption-based to generation-based intensity.

## h100_llm_serving_2024-05-12_week.csv

Modelled power in watts of one NVIDIA H100 80GB HBM3 serving Llama-3.1-8B with vLLM 0.10.1.1. Each row is one hour (`interval_start`, UTC), and the power is constant within the hour.

- **Measurement:** GPU power was measured with NVML at a sweep of fixed request rates on two H100 boards. The power curve is the mean of the two sweeps.
- **Load:** each hour's request rate follows the Azure LLM inference trace 2024, conversation workload. The busiest hour is scaled to 8 requests per second, and each hour's power is the power curve at that rate, by linear interpolation.
- **Check:** replays of one trace day (2024-05-14, 60 s per trace hour) on two other H100 boards matched this mapping with 3.0% and 4.2% median hourly error. The mapping's energy was 3% and 4% below the measured energy.
- **Azure trace:** `AzureLLMInferenceTrace_conv_1week.csv` from the Azure Public Dataset, https://github.com/Azure/AzurePublicDataset, licensed under CC BY 4.0 (https://creativecommons.org/licenses/by/4.0/). Only the hourly request counts are used here. Citation: J. Stojkovic, C. Zhang, Í. Goiri, J. Torrellas and E. Choukse, "DynamoLLM: Designing LLM Inference Clusters for Performance and Energy Efficiency", HPCA 2025.
