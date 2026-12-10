# Chapter 3 measurement: stage energy with and without reuse

Runs on kabylake and measures on the node gisele, where Kepler v0.12 reads the CPU's RAPL
energy counters. It needs only Python 3.7 or newer and kubectl; nothing has to be installed.

## 1. Copy the folder to kabylake (on your Mac)

    scp -r ch3-measurement kabylake:~/

Use the same host name you use for `ssh`.

## 2. Calibrate (about 10 minutes)

    cd ~/ch3-measurement
    python3 ch3_measure.py calibrate

Runs one pipeline on gisele and prints the work time and energy of each stage, plus a
`--rows` value that gives about 45 seconds per filter and anonymize stage.

## 3. Run (roughly 1 to 1.5 hours per repetition)

    nohup python3 ch3_measure.py run --rows <value from step 2> --reps 3 > run.log 2>&1 &
    tail -f run.log

It keeps running after you log out. If it stops, run the same command again: pods that
are already measured are skipped.

## 4. Analyze

    python3 ch3_measure.py analyze

Prints predicted against measured energy and writes `results/summary.csv` (one row per
configuration and repetition) and `results/stage_profile.csv` (energy per stage).

## What it measures

- Stages: filter, anonymize, aggregate, compress to JSON, compress to CSV, with the
  parameters of the PRE-Share Data configuration, on synthetic shipments data.
- Configurations: C1 = the two PRE-Share Data pipelines (they share only the filter);
  C2 = two pipelines sharing filter -> anonymize; C3 = four pipelines sharing
  filter -> anonymize.
- Baseline: every pipeline runs separately. Reuse: the common stages run once and all
  pipelines continue from their output.
- Every stage is its own container, so Kepler reports its energy
  (`kepler_container_cpu_joules_total`, zone `package`). This is the CPU-package energy that
  Kepler assigns to the container by its CPU time. Node energy (all of gisele, including idle
  power and other pods) is recorded per pod as well.
- Each stage container stays alive 40 seconds after its work, without using CPU, so that
  Prometheus (30-second scrape interval) records its final value.
- Prediction, from the model: E_reuse = E_baseline - (n - 1) * E_common, where E_common is
  the measured energy of the common stages of one pipeline. The data-transmission terms are
  not measured because everything runs on one node.
- Runs avoid minutes 14 to 25 of each hour, when the backup job runs on gisele.
