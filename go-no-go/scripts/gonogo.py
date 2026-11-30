#!/usr/bin/env python3
"""gonogo.py -- the go/no-go plan of an experiment family: what makes it a success worth
adopting, what makes it a failure to table, and the budget for finding out.

Standard library only.  The plan is stored on the family in the experiment-reporter's
registry (experiments/registry.json), and report.py judges it at the start of every report,
so this script needs the experiment-reporter skill beside it.

Commands
  gonogo.py set --family F --success C ... --failure C ... [--run-hours H] [--rss-gb G]
                [--subject k=v ...] [--adopt TEXT] [--table TEXT]
        write the plan.  Allowed until a run uses the budget; after that the plan is frozen.
  gonogo.py amend --family F --reason TEXT [any option of set]
        change a frozen plan.  The previous values are kept, with the reason and the time.
  gonogo.py propose --family F [--success C ...] [--failure C ...] [--settings N]
        derive a run-hours budget (and a memory cap) from the reference row and the criteria.
  gonogo.py decide --family F --outcome adopt|table [--note TEXT]
        record the user's decision beside the verdict it was taken on.
  gonogo.py show [--family F]
        print the plans in full with their current verdicts.

A criterion C is one of
  "nodes <= 0.5 * ref"   relative: a factor of the reference row's value of the same measure
  "time <= 2h"           absolute; a measure taken from elapsed time needs a unit: s, min or h
  "finishes"             (success only) the run reached the family's done_regex
All success criteria must hold for a success; any one failure criterion makes a failure.
"""
import argparse
import math
import re
import sys
from datetime import datetime
from pathlib import Path

REPORTER = Path(__file__).resolve().parents[2] / "experiment-reporter" / "scripts"
if not (REPORTER / "report.py").exists():
    sys.exit(f"gonogo.py: needs the experiment-reporter skill: {REPORTER / 'report.py'} not found")
sys.path.insert(0, str(REPORTER))
import report as R  # noqa: E402

TIME_UNITS = {"s": 1, "min": 60, "h": 3600}
MEMORY_HEADROOM = 1.5   # proposed memory cap = reference peak x this (a proposal the user approves)
NUM = r"[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?"


def fail(msg):
    raise R.RegistryError(msg)


def number(s):
    v = float(s)
    return int(v) if v.is_integer() else v


def measure(fam, name):
    m = next((m for m in fam["measures"] if m["name"] == name), None)
    if m is None:
        fail(f"family {fam['id']} has no measure {name!r} (measures: "
             f"{', '.join(m['name'] for m in fam['measures'])}); add it to the family first")
    return m


def parse_criterion(text, fam):
    t = text.strip()
    if t == "finishes":
        return {"finishes": True}
    mt = re.match(r"^(.+?)\s*(<=|>=|<|>)\s*(.+)$", t)
    if not mt:
        fail(f"cannot read criterion {text!r}: write 'measure op value', e.g. 'nodes <= 0.5 * ref'")
    name, op, rhs = mt.group(1).strip(), mt.group(2), mt.group(3).strip()
    m = measure(fam, name)
    rel = re.match(rf"^({NUM})\s*(?:\*|x|×)\s*ref$", rhs)
    if rel:
        return {"measure": name, "op": op, "value": number(rel.group(1)), "of": "ref"}
    ab = re.match(rf"^({NUM})\s*(s|min|h)?$", rhs)
    if not ab:
        fail(f"cannot read the value in {text!r}: a number, a number with s/min/h, or 'F * ref'")
    v, unit = float(ab.group(1)), ab.group(2)
    if m.get("from") == "elapsed":
        if unit is None:
            fail(f"{text!r}: {name} is elapsed time; give a unit (s, min or h)")
        v *= TIME_UNITS[unit]
    elif unit is not None:
        fail(f"{text!r}: time units apply only to an elapsed-time measure, and {name} is not one")
    return {"measure": name, "op": op, "value": number(v)}


def setup(regpath, fid):
    reg = R.load(regpath)
    fam = next((f for f in reg["families"] if f["id"] == fid), None)
    if fam is None:
        fail(f"no family {fid!r} (known: {', '.join(f['id'] for f in reg['families'])}); "
             f"set the family up first (experiment-reporter, references/registry.md)")
    runs = [r for r in reg["runs"] if r["family"] == fid]
    return reg, fam, runs, R.ps_table()


def rows_of(fam, runs, procs):
    if not runs:
        return None
    _, rows = R.family_report(fam, runs, procs, datetime.now().timestamp(), {}, {})
    return rows


def plan_fields(a, fam):
    """the plan fields given on the command line"""
    out = {}
    if a.success:
        out["success"] = [parse_criterion(c, fam) for c in a.success]
    if a.failure:
        out["failure"] = [parse_criterion(c, fam) for c in a.failure]
    budget = {}
    if a.run_hours is not None:
        budget["run_hours"] = a.run_hours
    if a.rss_gb is not None:
        budget["rss_gb"] = a.rss_gb
    waived = getattr(a, "no_budget", None)
    if waived is not None:
        if budget:
            fail("--no-budget cannot be combined with --run-hours or --rss-gb")
        if not waived.strip():
            fail("--no-budget needs the reason the trial has no budget")
        out["budget"], out["no_budget"] = {}, waived
    elif budget:
        out["budget"] = budget
    if a.subject:
        out["subject"] = dict(kv.split("=", 1) for kv in a.subject)
    if getattr(a, "require", None):
        out["require"] = a.require
    if getattr(a, "include_reference", False):
        out["include_reference"] = True
    for k in ("adopt", "table"):
        if getattr(a, k):
            out[k] = getattr(a, k)
    return out


def cmd_set(regpath, a):
    reg, fam, runs, procs = setup(regpath, a.family)
    if "plan" in fam:
        used = R.budget_runs(fam["plan"], runs, procs)
        if used or fam["plan"].get("decision"):
            fail(f"family {fam['id']}'s plan is frozen ({len(used)} run(s) have used its budget"
                 f"{', and it is decided' if fam['plan'].get('decision') else ''}); "
                 f"change it with amend --reason")
    fields = plan_fields(a, fam)
    for k in ("success", "failure", "budget"):
        if k not in fields:
            fail(f"set needs --{k.replace('budget', 'run-hours and/or --rss-gb, or --no-budget REASON')}")
    plan = {"set": datetime.now().isoformat(timespec="seconds"), **fields}
    going = [r["id"] for r in runs if "recorded" not in r and R.run_elapsed(r, procs)[1]]
    if going:
        plan["set_with_runs"] = going
    fam["plan"] = plan
    R.save(regpath, reg)
    print(f"plan set for {fam['id']}" + (f" (runs already going: {', '.join(going)})" if going else ""))
    print(describe(fam, runs, procs))


def cmd_amend(regpath, a):
    reg, fam, runs, procs = setup(regpath, a.family)
    if "plan" not in fam:
        fail(f"family {fam['id']} has no plan to amend; use set")
    plan = fam["plan"]
    if plan.get("decision"):
        fail(f"family {fam['id']}'s plan is decided ({plan['decision']['outcome']}); "
             f"a new question needs a new family")
    fields = plan_fields(a, fam)
    if not fields:
        fail("amend changes nothing: give at least one option of set")
    used = R.budget_runs(plan, runs, procs)
    changed = set(fields)
    if "budget" in fields:
        changed.add("no_budget")       # a new budget replaces a waiver, and a waiver a budget
    plan.setdefault("amendments", []).append({
        "at": datetime.now().isoformat(timespec="seconds"), "reason": a.reason,
        "runs_so_far": len(used), "previous": {k: plan.get(k) for k in sorted(changed)}})
    if "budget" in fields and "no_budget" not in fields:
        plan.pop("no_budget", None)
    plan.update(fields)
    R.save(regpath, reg)
    print(f"plan amended for {fam['id']} after {len(used)} run(s): {a.reason}")
    print(describe(fam, runs, procs))


def growing(m):
    return m.get("grows", m.get("from") == "elapsed")


def cmd_propose(regpath, a):
    reg, fam, runs, procs = setup(regpath, a.family)
    plan = dict(fam.get("plan", {}))
    plan.update(plan_fields(a, fam))
    if "failure" not in plan:
        fail("propose needs failure criteria (from --failure or the family's plan): the budget "
             "is the cost of reaching a verdict, and a failure criterion is what bounds it")
    rows = rows_of(fam, runs, procs)
    if not rows:
        fail(f"family {fam['id']} has no runs: record or register the reference first")
    ref = rows[0]
    tm = next((m for m in fam["measures"] if m.get("from") == "elapsed"), None)
    if tm is None or ref["values"].get(tm["name"]) is None:
        fail(f"family {fam['id']}: the reference row {ref['id']} has no elapsed time to scale from")
    tv = ref["values"][tm["name"]]
    t_ref, exact = tv[0], tv[3] in ("exact", "approx")
    lines = [f"Reference {ref['id']}: {R.fmt_value(tv, tm)}"
             + ("" if exact else " (not finished: a lower bound, so the proposal is one too)")]
    # the horizon: when the slowest candidate run is decided at the latest, assuming the run
    # time grows in proportion to the measure a failure criterion bounds
    horizons = []
    for c in plan["failure"]:
        if c.get("finishes") or c["op"] not in (">", ">="):
            continue
        m = measure(fam, c["measure"])
        if not growing(m):
            continue
        if c.get("of") == "ref":
            h = c["value"] * t_ref
            why = f"{R.fmt_criterion(c, fam)}: decided by {c['value']:g} × the reference time"
        elif m is tm:
            h = c["value"]
            why = f"{R.fmt_criterion(c, fam)}: decided at that time"
        else:
            rv = ref["values"].get(c["measure"])
            if not rv or rv[3] not in ("exact", "approx") or not rv[0]:
                continue
            h = t_ref * c["value"] / rv[0]
            why = (f"{R.fmt_criterion(c, fam)}: the reference took {R.fmt_value(tv, tm)} for "
                   f"{R.fmt_value(rv, m)} {c['measure']}, so about {R.fmt_value((h,) * 3 + ('exact',), tm)}")
        horizons.append((h, why))
    if not horizons:
        fail("no failure criterion bounds the run time (none is '>' on a growing measure, with a "
             "reference value to scale from): set the budget by hand")
    h, why = min(horizons)
    lines.append(f"Each candidate run is decided within {R.fmt_value((h,) * 3 + ('exact',), tm)} ({why}).")
    ratio_claim = any(c.get("of") == "ref" and max(c["value"], 1 / c["value"])
                      < fam.get("category_ratio", R.DEFAULT_CATEGORY_RATIO)
                      for c in plan["failure"] + plan.get("success", []) if not c.get("finishes"))
    reps = 3 if ratio_claim else 1
    subj = plan.get("subject", {})
    pool = rows if plan.get("include_reference") else rows[1:]
    present = [r for r in pool if all(r["params"].get(k) == str(v) for k, v in subj.items())]
    settings = a.settings or max(1, len(present))
    extra_ref = max(0, 3 - ref.get("n", 1)) if ratio_claim else 0
    lines.append(f"{settings} candidate setting(s) × {reps} run(s) each"
                 + (" (the criteria are ratios under the category ratio: triplicates)" if ratio_claim else "")
                 + (f", plus {extra_ref} reference rerun(s) to make three" if extra_ref else "") + ".")
    total_h = (settings * reps * h + extra_ref * t_ref) / 3600
    budget_h = math.ceil(total_h * 2) / 2
    lines.append(f"Proposed budget: {budget_h:g} run-hours (from {total_h:.2f}, rounded up to the half hour).")
    opts = f"--run-hours {budget_h:g}"
    peak = next((m for m in fam["measures"] if m.get("unit") == "GB" and growing(m)
                 and ref["values"].get(m["name"]) and ref["values"][m["name"]][3] in ("exact", "approx")), None)
    if peak:
        pv = ref["values"][peak["name"]][0]
        cap = round(pv * MEMORY_HEADROOM, 1)
        lines.append(f"Proposed memory cap: {cap:g} GB per run ({MEMORY_HEADROOM:g} × the reference's {peak['name']} {pv:g} GB).")
        lim = reg.get("limits", {}).get("rss_gb")
        conc = settings * reps
        if lim and cap * conc > lim:
            lines.append(f"⚠ {conc} runs at once could reach {cap * conc:.1f} GB, over the {lim:g} GB "
                         f"limit: run at most {int(lim // cap)} at a time.")
        opts += f" --rss-gb {cap:g}"
    lines.append(f"Options for set: {opts}")
    print("\n".join(lines))


def cmd_decide(regpath, a):
    reg, fam, runs, procs = setup(regpath, a.family)
    if "plan" not in fam:
        fail(f"family {fam['id']} has no plan")
    if fam["plan"].get("decision"):
        fail(f"family {fam['id']} is already decided: {fam['plan']['decision']}")
    rows = rows_of(fam, runs, procs)
    verdict = R.plan_status(fam, runs, rows, procs)["verdict"] if rows else "no runs"
    dec = {"outcome": {"adopt": "adopted", "table": "tabled"}[a.outcome],
           "at": datetime.now().isoformat(timespec="seconds"), "verdict": verdict}
    if a.note:
        dec["note"] = a.note
    fam["plan"]["decision"] = dec
    R.save(regpath, reg)
    print(f"{fam['id']}: {dec['outcome']} on the verdict '{verdict}'")


def describe(fam, runs, procs):
    p = fam["plan"]
    out = [f"### {fam['id']}: {fam['question']}",
           f"Set {p['set']}" + (f", while {', '.join(p['set_with_runs'])} were going" if p.get("set_with_runs") else "")]
    cand = "every row" if p.get("include_reference") else "every row but the reference"
    if p.get("subject"):
        cand += " with " + ", ".join(f"{k} = {v}" for k, v in p["subject"].items())
    out.append(f"Candidates: {cand}; success needs "
               + ("all of them" if p.get("require") == "all" else "any one of them"))
    out.append("Success (all of): " + "; ".join(R.fmt_criterion(c, fam) for c in p["success"]))
    out.append("Failure (any of): " + "; ".join(R.fmt_criterion(c, fam) for c in p["failure"]))
    b = p["budget"]
    if not b:
        out.append(f"Budget: none ({p['no_budget']})")
    else:
        out.append("Budget: " + ", ".join(([f"{b['run_hours']:g} run-hours"] if "run_hours" in b else [])
                                          + ([f"{b['rss_gb']:g} GB per run"] if "rss_gb" in b else [])))
    if p.get("adopt"):
        out.append(f"Adopting means: {p['adopt']}")
    if p.get("table"):
        out.append(f"Tabling means: {p['table']}")
    for am in p.get("amendments", []):
        prev = "; ".join(f"{k} was {v}" for k, v in am["previous"].items())
        out.append(f"Amended {am['at']} after {am['runs_so_far']} run(s): {am['reason']} ({prev})")
    rows = rows_of(fam, runs, procs)
    if rows:
        out.append("Now: " + R.plan_status(fam, runs, rows, procs)["line"].split(": ", 1)[1])
    else:
        out.append("Now: no runs yet.")
    if p.get("decision"):
        d = p["decision"]
        out.append(f"Decision: {d['outcome']} {d['at']} on the verdict '{d['verdict']}'"
                   + (f": {d['note']}" if d.get("note") else ""))
    return "\n".join(out)


def cmd_show(regpath, a):
    reg = R.load(regpath)
    procs = R.ps_table()
    fams = [f for f in reg["families"] if "plan" in f and (not a.family or f["id"] == a.family)]
    if a.family and not fams:
        fail(f"family {a.family!r} has no plan (or does not exist)")
    for fam in fams:
        print(describe(fam, [r for r in reg["runs"] if r["family"] == fam["id"]], procs) + "\n")
    without = [f["id"] for f in reg["families"] if "plan" not in f]
    if without and not a.family:
        print(f"No plan: {', '.join(without)}.")


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--registry", type=Path)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def plan_options(p, required):
        p.add_argument("--family", required=True)
        p.add_argument("--success", action="append", required=required, help="a criterion; repeatable")
        p.add_argument("--failure", action="append", required=required, help="a criterion; repeatable")
        p.add_argument("--run-hours", type=float, help="budget: run-hours summed over the family's runs")
        p.add_argument("--rss-gb", type=float, help="budget: resident memory cap per run, GB")
        p.add_argument("--no-budget", metavar="REASON",
                       help="the user decided this trial has no budget; REASON says why (e.g. free compute)")
        p.add_argument("--subject", action="append", help="k=v: the candidate rows (default: all but the reference)")
        p.add_argument("--require", choices=("any", "all"),
                       help="success needs any candidate (which setting wins; default) or all (it works on every instance)")
        p.add_argument("--include-reference", action="store_true",
                       help="the reference row is a candidate too (questions over instances, not settings)")
        p.add_argument("--adopt", help="what adopting means in the workflow")
        p.add_argument("--table", help="what tabling means")

    plan_options(sub.add_parser("set"), True)
    am = sub.add_parser("amend")
    plan_options(am, False)
    am.add_argument("--reason", required=True)
    pr = sub.add_parser("propose")
    pr.add_argument("--family", required=True)
    pr.add_argument("--success", action="append")
    pr.add_argument("--failure", action="append")
    pr.add_argument("--subject", action="append")
    pr.add_argument("--settings", type=int, help="number of candidate settings (default: those present)")
    pr.add_argument("--include-reference", action="store_true")
    pr.set_defaults(run_hours=None, rss_gb=None, adopt=None, table=None, require=None)
    de = sub.add_parser("decide")
    de.add_argument("--family", required=True)
    de.add_argument("--outcome", choices=("adopt", "table"), required=True)
    de.add_argument("--note")
    sh = sub.add_parser("show")
    sh.add_argument("--family")
    a = ap.parse_args()
    try:
        regpath = a.registry.expanduser().resolve() if a.registry else R.find_registry(Path.cwd())
        cmd = {"set": cmd_set, "amend": cmd_amend, "propose": cmd_propose,
               "decide": cmd_decide, "show": cmd_show}[a.cmd]
        if a.cmd in ("set", "amend", "decide"):
            # these load, modify and save the registry: hold the reporter's lock throughout,
            # so a run registered at the same moment is not overwritten
            with R.registry_lock(regpath):
                cmd(regpath, a)
        else:
            cmd(regpath, a)
    except R.RegistryError as e:
        sys.exit(f"gonogo.py: {e}")


if __name__ == "__main__":
    main()
