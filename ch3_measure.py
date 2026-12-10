#!/usr/bin/env python3
"""Chapter 3: measure the stage-level energy of data-sharing pipelines with and without reuse.

Runs on a machine with kubectl access to the cluster (for example kabylake). Every pipeline
runs as one pod on the measured node, and every stage is a separate container, so Kepler
reports the energy of each stage. The stages follow the PRE-Share Data stages
(filtering, anonymization, aggregation, compression to JSON or CSV).

  python3 ch3_measure.py calibrate              # runs one pipeline, prints the work time per stage
  python3 ch3_measure.py run --reps 3           # all configurations, with and without reuse
  python3 ch3_measure.py enrich                 # adds memory energy (E_mem) and monitoring energy (E_ob)
  python3 ch3_measure.py analyze                # predicted vs measured energy
  python3 ch3_measure.py manifest C2 reuse      # prints one pod manifest (no cluster access)

Only the Python standard library and kubectl are needed. Prometheus must be reachable at
--prom (default http://localhost:9090); the script starts a port-forward if it is not.
"""
import argparse
import base64
import csv
import json
import math
import os
import random
import statistics
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

# --------------------------------------------------------------------------- in-pod code
# Written into each pod by the first container and then run by every stage container.
STAGE_CODE = r'''
import csv, gzip, hashlib, json, os, random, sys, time

def load(path):
    with open(path) as f:
        return json.load(f)

def dump(records, path):
    with open(path, "w") as f:
        json.dump(records, f)

def gen(out, rows, seed):
    rnd = random.Random(int(seed))
    n_customers = 50000
    names = ["Customer %05d %s" % (i, rnd.choice(["GmbH", "s.r.o.", "AG", "Ltd", "SE"]))
             for i in range(n_customers)]
    dests = ["Prague", "Brno", "Ostrava", "Plzen", "Berlin", "Dresden", "Vienna", "Munich"]
    recs = []
    for i in range(int(rows)):
        c = rnd.randrange(n_customers)
        recs.append({"shipment_id": i, "week": rnd.randint(1, 52), "customer_id": c,
                     "customer_name": names[c], "item_id": rnd.randrange(5000),
                     "quantity": rnd.randint(1, 100), "weight_kg": round(rnd.uniform(0.5, 500.0), 2),
                     "destination": rnd.choice(dests)})
    dump(recs, out)
    return len(recs), len(recs)

def filtering(inp, out, column, operation, threshold):
    data = load(inp)
    t = float(threshold)
    if operation == "greater_than":
        res = [r for r in data if r[column] > t]
    elif operation == "less_than":
        res = [r for r in data if r[column] < t]
    elif operation == "equal_to":
        res = [r for r in data if r[column] == t]
    else:
        raise ValueError("unsupported operation " + operation)
    dump(res, out)
    return len(data), len(res)

def anonymize(inp, out, columns):
    data = load(inp)
    cols = columns.split(",")
    for r in data:
        for c in cols:
            if c in r:
                r[c] = hashlib.sha256(str(r[c]).encode()).hexdigest()
    dump(data, out)
    return len(data), len(data)

def aggregate(inp, out, groupby, column, function):
    if function != "count":
        raise ValueError("only count is implemented, as in the PRE-Share Data configuration")
    data = load(inp)
    acc = {}
    for r in data:
        if r.get(column) is not None:
            acc[r[groupby]] = acc.get(r[groupby], 0) + 1
    res = [{groupby: k, column + "_count": v} for k, v in acc.items()]
    dump(res, out)
    return len(data), len(res)

def compressjson(inp, out):
    data = load(inp)
    with gzip.open(out, "wt", encoding="utf-8") as f:
        f.write(json.dumps(data))
    return len(data), len(data)

def compresscsv(inp, out):
    data = load(inp)
    with gzip.open(out, "wt", newline="") as f:
        if data:
            w = csv.DictWriter(f, fieldnames=list(data[0].keys()))
            w.writeheader()
            w.writerows(data)
    return len(data), len(data)

STAGES = {"gen": gen, "filter": filtering, "anonymize": anonymize, "aggregate": aggregate,
          "compressjson": compressjson, "compresscsv": compresscsv}

if __name__ == "__main__":
    stage, args = sys.argv[1], sys.argv[2:]
    t0, w0 = time.time(), time.monotonic()
    rows_in, rows_out = STAGES[stage](*args)
    work = time.monotonic() - w0
    out_path = args[0] if stage == "gen" else args[1]
    print("CH3RESULT " + json.dumps({"stage": stage, "work_s": round(work, 3), "start_unix": round(t0, 3),
          "end_unix": round(t0 + work, 3), "rows_in": rows_in, "rows_out": rows_out,
          "bytes_out": os.path.getsize(out_path)}), flush=True)
    if stage != "gen":
        time.sleep(float(os.environ.get("SETTLE", "40")))   # keep the container alive until Prometheus scrapes its final value
'''

# --------------------------------------------------------------------------- experiment definition
# Stage parameters as in the PRE-Share Data configuration (data/shipments_pipeline_config.yaml).
STAGE_ARGS = {
    "filter": ["week", "greater_than", "3"],
    "anonymize": ["customer_name"],
    "aggregate": ["customer_id", "item_id", "count"],
    "compressjson": [],
    "compresscsv": [],
}
OUT_EXT = {"compressjson": ".json.gz", "compresscsv": ".csv.gz"}

# Each configuration is a set of pipelines (one per consumer); the common prefix runs once under reuse.
CONFIGS = {
    # the two pipelines of the PRE-Share Data example: they share only the filter stage
    "C1": [["filter", "anonymize", "aggregate", "compressjson"],
           ["filter", "aggregate", "compressjson"]],
    # two pipelines that share filter -> anonymize
    "C2": [["filter", "anonymize", "compressjson"],
           ["filter", "anonymize", "compresscsv"]],
    # four pipelines that share filter -> anonymize
    "C3": [["filter", "anonymize", "compressjson"],
           ["filter", "anonymize", "compresscsv"],
           ["filter", "anonymize", "aggregate", "compressjson"],
           ["filter", "anonymize", "aggregate", "compresscsv"]],
}


def common_prefix(pipelines):
    prefix = []
    for stages in zip(*pipelines):
        if all(s == stages[0] for s in stages):
            prefix.append(stages[0])
        else:
            break
    return prefix


def plan_pods(config, variant):
    """Returns a list of pods; each pod is (pipeline label, list of steps).
    A step is (container name, stage, input path, output path, role)."""
    pipelines = CONFIGS[config]
    prefix = common_prefix(pipelines)
    pods = []
    if variant == "base":
        for i, stages in enumerate(pipelines, 1):
            steps, inp = [], "/work/input.json"
            for j, st in enumerate(stages, 1):
                out = "/work/s%d%s" % (j, OUT_EXT.get(st, ".json"))
                role = "common" if j <= len(prefix) else "unique"
                steps.append(("s%d-%s" % (j, st), st, inp, out, role))
                inp = out
            pods.append(("p%d" % i, steps))
    else:
        steps, inp = [], "/work/input.json"
        for j, st in enumerate(prefix, 1):
            out = "/work/c%d.json" % j
            steps.append(("c%d-%s" % (j, st), st, inp, out, "common"))
            inp = out
        shared = inp
        for i, stages in enumerate(pipelines, 1):
            inp = shared
            for j, st in enumerate(stages[len(prefix):], len(prefix) + 1):
                out = "/work/p%ds%d%s" % (i, j, OUT_EXT.get(st, ".json"))
                steps.append(("p%d-s%d-%s" % (i, j, st), st, inp, out, "unique"))
                inp = out
        pods.append(("all", steps))
    return pods


def pod_manifest(name, steps, args, labels):
    code = base64.b64encode(STAGE_CODE.encode()).decode()
    mount = [{"name": "work", "mountPath": "/work"}]
    res = {"requests": {"cpu": "1", "memory": "1Gi"}, "limits": {"memory": args.mem_limit}}
    init = [{
        "name": "gen", "image": args.image, "env": [{"name": "CODE_B64", "value": code}],
        "command": ["sh", "-c", "echo \"$CODE_B64\" | base64 -d > /work/stage.py && "
                    "python /work/stage.py gen /work/input.json %d %d" % (args.rows, args.seed)],
        "volumeMounts": mount, "resources": res}]
    for cname, st, inp, out, _role in steps:
        init.append({"name": cname, "image": args.image,
                     "command": ["python", "/work/stage.py", st, inp, out] + STAGE_ARGS[st],
                     "env": [{"name": "SETTLE", "value": str(args.settle)}],
                     "volumeMounts": mount, "resources": res})
    return {
        "apiVersion": "v1", "kind": "Pod",
        "metadata": {"name": name, "labels": dict(labels, app="ch3-measure")},
        "spec": {"nodeName": args.node, "restartPolicy": "Never", "terminationGracePeriodSeconds": 5,
                 "initContainers": init,
                 "containers": [{"name": "done", "image": args.image, "command": ["true"],
                                 "resources": {"requests": {"cpu": "10m", "memory": "16Mi"}}}],
                 "volumes": [{"name": "work", "emptyDir": {}}]},
    }

# --------------------------------------------------------------------------- cluster helpers


def kubectl(*a, input_text=None, check=True):
    r = subprocess.run(["kubectl"] + list(a), input=input_text, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise RuntimeError("kubectl %s failed: %s" % (" ".join(a[:3]), r.stderr.strip()))
    return r.stdout


def prom_query(args, query, at=None, retry=True):
    params = {"query": query}
    if at is not None:
        params["time"] = "%.3f" % at
    url = args.prom.rstrip("/") + "/api/v1/query?" + urllib.parse.urlencode(params)
    try:
        with urllib.request.urlopen(url, timeout=30) as r:
            data = json.load(r)
    except OSError:
        if not retry:
            raise
        ensure_prometheus(args)          # the port-forward may have dropped; start it again
        return prom_query(args, query, at, retry=False)
    if data.get("status") != "success":
        raise RuntimeError("Prometheus query failed: %s" % query)
    return [float(x["value"][1]) for x in data["data"]["result"]]


_PF = None


def ensure_prometheus(args):
    global _PF
    try:
        prom_query(args, "up", retry=False)
        return
    except Exception:
        pass
    if _PF is not None:
        _PF.terminate()
    port = urllib.parse.urlparse(args.prom).port or 9090
    print("Prometheus not reachable, starting: kubectl -n monitoring port-forward svc/prometheus-server %d:80" % port,
          flush=True)
    _PF = subprocess.Popen(["kubectl", "-n", "monitoring", "port-forward", "svc/prometheus-server",
                            "%d:80" % port], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(30):
        time.sleep(1)
        try:
            prom_query(args, "up", retry=False)
            return
        except Exception:
            pass
    sys.exit("Prometheus is not reachable at %s" % args.prom)


def k8s_time(s):
    return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def overlaps_backup(start, end, minute_from, minute_to):
    """True if [start, end] (unix seconds) overlaps minute_from..minute_to of any hour."""
    t = datetime.fromtimestamp(start).replace(minute=0, second=0, microsecond=0) - timedelta(hours=1)
    while t.timestamp() <= end:
        w0 = (t + timedelta(minutes=minute_from)).timestamp()
        w1 = (t + timedelta(minutes=minute_to)).timestamp()
        if start < w1 and end > w0:
            return True
        t += timedelta(hours=1)
    return False


def wait_for_safe_window(args, expected_s):
    if args.no_backup_wait:
        return
    if expected_s > (60 - (args.backup_to - args.backup_from)) * 60:
        print("  note: this pod is expected to take longer than the gap between two backups", flush=True)
        return
    while overlaps_backup(time.time(), time.time() + expected_s, args.backup_from, args.backup_to):
        print("  waiting: the hourly backup job on %s runs around minute 17" % args.node, flush=True)
        time.sleep(30)


def run_pod(args, config, variant, rep, pipe, steps, writers):
    uid = "%04x" % random.randrange(16 ** 4)
    name = ("ch3-%s-%s-%s-r%d-%s" % (config, variant, pipe, rep, uid)).lower()
    expected = len(steps) * (args.settle + args.expected_work) + 120
    wait_for_safe_window(args, expected)
    others = len([l for l in kubectl("get", "pods", "-A", "--no-headers", "--field-selector",
                                     "spec.nodeName=%s,status.phase=Running" % args.node).splitlines() if l.strip()])
    manifest = pod_manifest(name, steps, args, {"config": config.lower(), "variant": variant, "rep": str(rep)})
    kubectl("apply", "-f", "-", input_text=json.dumps(manifest))
    print("  %s: started (%d stages)" % (name, len(steps)), flush=True)
    t_start = time.time()
    while True:
        time.sleep(5)
        pod = json.loads(kubectl("get", "pod", name, "-o", "json"))
        phase = pod["status"].get("phase")
        if phase in ("Succeeded", "Failed"):
            break
        if time.time() - t_start > args.timeout:
            kubectl("delete", "pod", name, "--wait=false", check=False)
            raise RuntimeError("%s did not finish within %d s" % (name, args.timeout))
    time.sleep(5)
    statuses = {s["name"]: s for s in pod["status"].get("initContainerStatuses", [])}
    rows, first, last = [], None, None
    for cname, st, inp, out, role in steps:
        s = statuses.get(cname, {})
        term = s.get("state", {}).get("terminated")
        if not term or term.get("exitCode") != 0:
            print("  WARNING: %s/%s did not complete: %s" % (name, cname, json.dumps(s.get("state"))))
            print(kubectl("logs", name, "-c", cname, check=False)[-2000:])
            continue
        cid = s["containerID"].split("://")[-1]
        started, finished = k8s_time(term["startedAt"]), k8s_time(term["finishedAt"])
        first = started if first is None else min(first, started)
        last = finished if last is None else max(last, finished)
        log = kubectl("logs", name, "-c", cname, check=False)
        rep_line = [l for l in log.splitlines() if l.startswith("CH3RESULT ")]
        info = json.loads(rep_line[-1][len("CH3RESULT "):]) if rep_line else {}
        rng = int(math.ceil(finished + 2 - (started - 60)))
        e = prom_query(args, 'max(max_over_time(kepler_container_cpu_joules_total{container_id="%s",zone="package"}[%ds]))'
                       % (cid, rng), at=finished + 2)
        c = prom_query(args, 'max(max_over_time(kepler_container_cpu_seconds_total{container_id="%s"}[%ds]))'
                       % (cid, rng), at=finished + 2)
        rows.append({"rep": rep, "config": config, "variant": variant, "pod": name, "pipeline": pipe,
                     "container": cname, "stage": st, "role": role, "container_id": cid,
                     "energy_J": round(e[0], 3) if e else "", "cpu_s": round(c[0], 3) if c else "",
                     "work_s": info.get("work_s", ""), "rows_in": info.get("rows_in", ""),
                     "rows_out": info.get("rows_out", ""), "bytes_out": info.get("bytes_out", ""),
                     "started": int(started), "finished": int(finished)})
    node_e = node_active = ""
    if first is not None:
        span = max(60, int(math.ceil(last - first)))
        ne = prom_query(args, 'sum(increase(kepler_node_cpu_joules_total{node_name="%s",zone="package"}[%ds]))'
                        % (args.node, span), at=last)
        na = prom_query(args, 'sum(increase(kepler_node_cpu_active_joules_total{node_name="%s",zone="package"}[%ds]))'
                        % (args.node, span), at=last)
        node_e = round(ne[0], 3) if ne else ""
        node_active = round(na[0], 3) if na else ""
    for r in rows:
        writers["stages"].writerow(r)
    writers["pods"].writerow({
        "rep": rep, "config": config, "variant": variant, "pod": name, "pipeline": pipe, "phase": phase,
        "rows": args.rows, "stages": len(steps), "stages_measured": len([r for r in rows if r["energy_J"] != ""]),
        "start": int(first or 0), "end": int(last or 0),
        "duration_s": int((last or 0) - (first or 0)), "node_energy_J": node_e, "node_active_energy_J": node_active,
        "running_pods_on_node": others,
        "overlaps_backup": overlaps_backup(first or 0, last or 0, args.backup_from, args.backup_to)})
    for f in writers["files"]:
        f.flush()
    if not args.keep_pods:
        kubectl("delete", "pod", name, "--wait=false", check=False)
    total = sum(r["energy_J"] for r in rows if r["energy_J"] != "")
    print("  %s: %s, %d of %d stages measured, stage energy %.1f J, node energy %s J"
          % (name, phase, len(rows), len(steps), total, node_e), flush=True)
    return rows


STAGE_FIELDS = ["rep", "config", "variant", "pod", "pipeline", "container", "stage", "role", "container_id",
                "energy_J", "cpu_s", "work_s", "rows_in", "rows_out", "bytes_out", "started", "finished"]
POD_FIELDS = ["rep", "config", "variant", "pod", "pipeline", "phase", "rows", "stages", "stages_measured", "start",
              "end", "duration_s", "node_energy_J", "node_active_energy_J", "running_pods_on_node", "overlaps_backup"]


def complete_pods(outdir):
    """Last complete pod per (rep, config, variant, pipeline), read from pods.csv."""
    path = os.path.join(outdir, "pods.csv")
    done = {}
    if os.path.exists(path):
        with open(path) as f:
            for p in csv.DictReader(f):
                if p["phase"] == "Succeeded" and p["stages"] == p["stages_measured"]:
                    done[(int(p["rep"]), p["config"], p["variant"], p["pipeline"])] = p
    return done


def open_writers(outdir, prefix=""):
    os.makedirs(outdir, exist_ok=True)
    w, files = {}, []
    for key, fields in (("stages", STAGE_FIELDS), ("pods", POD_FIELDS)):
        path = os.path.join(outdir, prefix + key + ".csv")
        new = not os.path.exists(path)
        f = open(path, "a", newline="")
        files.append(f)
        w[key] = csv.DictWriter(f, fieldnames=fields)
        if new:
            w[key].writeheader()
    w["files"] = files
    return w

# --------------------------------------------------------------------------- commands


def cmd_manifest(args):
    for pipe, steps in plan_pods(args.config, args.variant):
        print(json.dumps(pod_manifest("ch3-%s-%s-%s-example" % (args.config.lower(), args.variant, pipe),
                                      steps, args, {"config": args.config.lower()}), indent=2))


def cmd_calibrate(args):
    ensure_prometheus(args)
    w = open_writers(args.out, prefix="calibrate_")
    pipe, steps = plan_pods("C3", "base")[3]   # filter -> anonymize -> aggregate -> compresscsv
    rows = run_pod(args, "C3", "base", 0, pipe, steps, w)
    print("\nWork time per stage with --rows %d:" % args.rows)
    for r in rows:
        print("  %-12s %7.1f s  %8s J" % (r["stage"], float(r["work_s"] or 0), r["energy_J"]))
    heavy = [float(r["work_s"]) for r in rows if r["stage"] in ("filter", "anonymize") and r["work_s"] != ""]
    if heavy:
        suggested = int(args.rows * args.target_work / min(heavy) / 100000 + 1) * 100000
        print("\nFor about %d s per filter/anonymize stage, use --rows %d" % (args.target_work, suggested))
        if suggested > 10000000:
            print("That needs more than about 11 GB of memory per stage; 10000000 is the safe maximum.")


def cmd_run(args):
    ensure_prometheus(args)
    done = complete_pods(args.out)          # lets an interrupted run continue where it stopped
    w = open_writers(args.out)
    rnd = random.Random(args.seed)
    configs = args.configs.split(",")
    for rep in range(1, args.reps + 1):
        order = configs[:]
        rnd.shuffle(order)
        for config in order:
            variants = ["base", "reuse"]
            rnd.shuffle(variants)
            for variant in variants:
                print("rep %d, %s, %s" % (rep, config, variant), flush=True)
                for pipe, steps in plan_pods(config, variant):
                    if (rep, config, variant, pipe) in done:
                        print("  already measured, skipping", flush=True)
                        continue
                    try:
                        run_pod(args, config, variant, rep, pipe, steps, w)
                    except Exception as e:
                        print("  ERROR: %s (continuing with the next pod)" % e, flush=True)
    print("Done. Results are in %s/stages.csv and %s/pods.csv" % (args.out, args.out))


def monitoring_container_ids(args):
    """Container IDs of the monitoring stack on the measured node (Kepler and the node exporter)."""
    pods = json.loads(kubectl("get", "pods", "-A", "-o", "json", "--field-selector", "spec.nodeName=%s" % args.node))
    ids, names = [], []
    for p in pods.get("items", []):
        ns, name = p["metadata"]["namespace"], p["metadata"]["name"]
        if ns == "kepler" or (ns == "monitoring" and "node-exporter" in name):
            names.append("%s/%s" % (ns, name))
            for cs in p.get("status", {}).get("containerStatuses", []):
                prev = cs.get("lastState", {}).get("terminated", {}).get("containerID")
                for cid in (cs.get("containerID"), prev):
                    if cid:
                        ids.append(cid.split("://")[-1])
    return sorted(set(ids)), names


def _write_csv(path, rows, fields):
    with open(path, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=fields)
        wr.writeheader()
        wr.writerows(rows)


def cmd_enrich(args):
    """Adds the memory energy of every stage (E_mem, RAPL zone dram) and the energy of the
    monitoring stack during every pod (E_ob) from Prometheus, without running anything again."""
    ensure_prometheus(args)
    valid = complete_pods(args.out)
    names = {p["pod"] for p in valid.values()}
    with open(os.path.join(args.out, "stages.csv")) as f:
        stages = [r for r in csv.DictReader(f) if r["pod"] in names]
    srows = []
    for r in stages:
        started, finished = int(r["started"]), int(r["finished"])
        rng = int(math.ceil(finished + 2 - (started - 60)))
        d = prom_query(args, 'max(max_over_time(kepler_container_cpu_joules_total{container_id="%s",zone="dram"}[%ds]))'
                       % (r["container_id"], rng), at=finished + 2)
        srows.append({"pod": r["pod"], "container_id": r["container_id"],
                      "energy_dram_J": round(d[0], 3) if d else ""})
    _write_csv(os.path.join(args.out, "stages_extra.csv"), srows, ["pod", "container_id", "energy_dram_J"])
    ids, mon_names = monitoring_container_ids(args)
    print("Monitoring containers counted as E_ob on %s: %s" % (args.node, ", ".join(mon_names) or "none found"))
    prows = []
    for p in valid.values():
        start, end = int(p["start"]), int(p["end"])
        span = max(60, end - start)
        vals = {}
        for zone in ("package", "dram"):
            v = prom_query(args, 'sum(increase(kepler_container_cpu_joules_total{container_id=~"%s",zone="%s"}[%ds]))'
                           % ("|".join(ids), zone, span), at=end) if ids else []
            vals[zone] = round(v[0], 3) if v else None
        total = "" if None in vals.values() else round(vals["package"] + vals["dram"], 3)
        prows.append({"pod": p["pod"], "monitoring_J": total,
                      "monitoring_package_J": "" if vals["package"] is None else vals["package"],
                      "monitoring_dram_J": "" if vals["dram"] is None else vals["dram"]})
    _write_csv(os.path.join(args.out, "pods_extra.csv"), prows,
               ["pod", "monitoring_J", "monitoring_package_J", "monitoring_dram_J"])
    missing = sum(1 for r in srows if r["energy_dram_J"] == "")
    print("Wrote stages_extra.csv (%d stages, %d without memory energy) and pods_extra.csv (%d pods)"
          % (len(srows), missing, len(prows)))


def _num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _ms(values):
    values = [v for v in values if v is not None]
    if not values:
        return "n/a"
    if len(values) == 1:
        return "%.1f" % values[0]
    return "%.1f ± %.1f" % (statistics.mean(values), statistics.stdev(values))


def _load_extra(path, key):
    if not os.path.exists(path):
        return {}
    with open(path) as f:
        return {r[key]: r for r in csv.DictReader(f)}


def _energy_cpu(r):
    return _num(r["energy_J"])


def _energy_op(r):
    a, b = _num(r["energy_J"]), _num(r.get("energy_dram_J"))
    return None if a is None or b is None else a + b


def _summarize(stages, pods, energy):
    summary = []
    for config in sorted({r["config"] for r in stages}):
        n = len(CONFIGS[config])
        for rep in sorted({int(r["rep"]) for r in stages if r["config"] == config}):
            sel = [r for r in stages if r["config"] == config and int(r["rep"]) == rep]
            base = [r for r in sel if r["variant"] == "base"]
            reuse = [r for r in sel if r["variant"] == "reuse"]
            exp_base = sum(len(s) for s in CONFIGS[config])
            exp_reuse = len(plan_pods(config, "reuse")[0][1])
            if len(base) != exp_base or len(reuse) != exp_reuse or any(energy(r) is None for r in base + reuse):
                continue
            e_base = sum(energy(r) for r in base)
            commons = [sum(energy(r) for r in base if r["pipeline"] == pipe and r["role"] == "common")
                       for pipe in sorted({r["pipeline"] for r in base})]
            e_pred = e_base - (n - 1) * statistics.mean(commons)
            e_meas = sum(energy(r) for r in reuse)
            pb = [p for p in pods if p["config"] == config and int(p["rep"]) == rep]
            def podsum(variant, key):
                v = [_num(p.get(key)) for p in pb if p["variant"] == variant]
                return round(sum(v), 1) if v and None not in v else None
            summary.append({
                "config": config, "rep": rep, "n": n, "common_stages": "+".join(common_prefix(CONFIGS[config])),
                "base_J": round(e_base, 1), "common_share_pct": round(100 * statistics.mean(commons) * n / e_base, 1),
                "predicted_reuse_J": round(e_pred, 1), "measured_reuse_J": round(e_meas, 1),
                "error_pct": round(100 * (e_meas - e_pred) / e_pred, 1),
                "predicted_saving_pct": round(100 * (e_base - e_pred) / e_base, 1),
                "measured_saving_pct": round(100 * (e_base - e_meas) / e_base, 1),
                "monitoring_base_J": podsum("base", "monitoring_J"), "monitoring_reuse_J": podsum("reuse", "monitoring_J"),
                "node_base_J": podsum("base", "node_energy_J"), "node_reuse_J": podsum("reuse", "node_energy_J"),
                "duration_base_s": podsum("base", "duration_s"), "duration_reuse_s": podsum("reuse", "duration_s")})
    return summary


def _print_table(title, summary):
    print("\n" + title + ", mean ± sd over repetitions")
    print("%-6s %-3s %-17s %-12s %-16s %-16s %-16s %-13s %-13s %-11s" % (
        "config", "n", "common stages", "share %", "baseline J", "predicted J", "measured J",
        "pred. save %", "meas. save %", "error %"))
    for config in sorted({s["config"] for s in summary}):
        S = [s for s in summary if s["config"] == config]
        print("%-6s %-3d %-17s %-12s %-16s %-16s %-16s %-13s %-13s %-11s" % (
            config, S[0]["n"], S[0]["common_stages"], _ms([s["common_share_pct"] for s in S]),
            _ms([s["base_J"] for s in S]), _ms([s["predicted_reuse_J"] for s in S]),
            _ms([s["measured_reuse_J"] for s in S]), _ms([s["predicted_saving_pct"] for s in S]),
            _ms([s["measured_saving_pct"] for s in S]), _ms([s["error_pct"] for s in S])))


def cmd_analyze(args):
    valid = complete_pods(args.out)
    pods = list(valid.values())
    names = {p["pod"] for p in pods}
    with open(os.path.join(args.out, "stages.csv")) as f:
        stages = [r for r in csv.DictReader(f) if r["pod"] in names]
    if len({p["rows"] for p in pods}) > 1:
        print("WARNING: the results mix different --rows values: %s" % sorted({p["rows"] for p in pods}))
    xs = _load_extra(os.path.join(args.out, "stages_extra.csv"), "container_id")
    xp = _load_extra(os.path.join(args.out, "pods_extra.csv"), "pod")
    for r in stages:
        r["energy_dram_J"] = xs.get(r["container_id"], {}).get("energy_dram_J", "")
    for p in pods:
        p["monitoring_J"] = xp.get(p["pod"], {}).get("monitoring_J", "")
    cpu = _summarize(stages, pods, _energy_cpu)
    if not cpu:
        sys.exit("No complete repetitions found in %s" % args.out)
    op = _summarize(stages, pods, _energy_op) if xs else []
    _print_table("E_cpu per stage (Kepler, RAPL zone package)", cpu)
    if op:
        _print_table("E_op = E_cpu + E_mem per stage (RAPL zones package + dram)", op)
    else:
        print("\n(Run 'enrich' first to add E_mem and E_ob.)")
    main_summary = op or cpu
    print("\nPer configuration, mean ± sd: monitoring energy E_ob (Kepler and node exporter on %s), "
          "node energy (all of %s, package) and duration" % (args.node, args.node))
    for config in sorted({s["config"] for s in main_summary}):
        S = [s for s in main_summary if s["config"] == config]
        print("%-4s E_ob base %-14s reuse %-14s | node base %-16s reuse %-16s | duration base %-12s reuse %-12s" % (
            config, _ms([s["monitoring_base_J"] for s in S]), _ms([s["monitoring_reuse_J"] for s in S]),
            _ms([s["node_base_J"] for s in S]), _ms([s["node_reuse_J"] for s in S]),
            _ms([s["duration_base_s"] for s in S]), _ms([s["duration_reuse_s"] for s in S])))
    path = os.path.join(args.out, "summary.csv")
    rows = [dict(s, energy="E_cpu") for s in cpu] + [dict(s, energy="E_op") for s in op]
    _write_csv(path, rows, ["energy"] + list(cpu[0].keys()))
    prof = {}
    for r in stages:
        if _num(r["energy_J"]) is not None:
            prof.setdefault((r["stage"], r["config"], r["variant"], r["role"]), []).append(r)
    path2 = os.path.join(args.out, "stage_profile.csv")
    with open(path2, "w", newline="") as f:
        wr = csv.writer(f)
        wr.writerow(["stage", "config", "variant", "role", "runs", "E_cpu_J_mean", "E_cpu_J_sd", "E_mem_J_mean",
                     "work_s_mean", "cpu_s_mean", "rows_in_mean", "bytes_out_mean"])
        for key in sorted(prof):
            R = prof[key]
            e = [float(r["energy_J"]) for r in R]
            m = [_num(r["energy_dram_J"]) for r in R]
            wr.writerow(list(key) + [len(R), round(statistics.mean(e), 2),
                                     round(statistics.stdev(e), 2) if len(e) > 1 else "",
                                     round(statistics.mean(m), 2) if m and None not in m else "",
                                     round(statistics.mean(_num(r["work_s"]) or 0 for r in R), 2),
                                     round(statistics.mean(_num(r["cpu_s"]) or 0 for r in R), 2),
                                     round(statistics.mean(_num(r["rows_in"]) or 0 for r in R)),
                                     round(statistics.mean(_num(r["bytes_out"]) or 0 for r in R))])
    flagged = [p["pod"] for p in pods if p["overlaps_backup"] == "True"]
    if flagged:
        print("\nNote: %d pod(s) overlapped the hourly backup window: %s" % (len(flagged), ", ".join(flagged)))
    print("\nWrote %s and %s" % (path, path2))


def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--node", default="gisele")
    common.add_argument("--image", default="python:3.12-slim")
    common.add_argument("--rows", type=int, default=4000000, help="records in the synthetic shipments data")
    common.add_argument("--seed", type=int, default=42)
    common.add_argument("--settle", type=int, default=40, help="seconds each stage stays alive after its work")
    common.add_argument("--mem-limit", default="16Gi")
    common.add_argument("--prom", default="http://localhost:9090")
    common.add_argument("--out", default="results")
    common.add_argument("--timeout", type=int, default=7200)
    common.add_argument("--expected-work", type=int, default=90, help="estimated work seconds per stage")
    common.add_argument("--backup-from", type=int, default=14, help="avoid runs from this minute of each hour")
    common.add_argument("--backup-to", type=int, default=25, help="... until this minute")
    common.add_argument("--no-backup-wait", action="store_true")
    common.add_argument("--keep-pods", action="store_true")
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("manifest", parents=[common])
    s.add_argument("config", choices=sorted(CONFIGS))
    s.add_argument("variant", choices=["base", "reuse"])
    s = sub.add_parser("calibrate", parents=[common])
    s.add_argument("--target-work", type=int, default=45)
    s = sub.add_parser("run", parents=[common])
    s.add_argument("--reps", type=int, default=3)
    s.add_argument("--configs", default=",".join(sorted(CONFIGS)))
    sub.add_parser("enrich", parents=[common])
    sub.add_parser("analyze", parents=[common])
    args = p.parse_args()
    try:
        {"manifest": cmd_manifest, "calibrate": cmd_calibrate, "run": cmd_run, "enrich": cmd_enrich,
         "analyze": cmd_analyze}[args.cmd](args)
    finally:
        if _PF is not None:
            _PF.terminate()


if __name__ == "__main__":
    main()
