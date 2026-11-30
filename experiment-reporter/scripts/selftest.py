#!/usr/bin/env python3
"""selftest.py -- known-answer checks of report.py's verdicts, on synthetic runs in a temporary
directory.  Each check fails with an AssertionError naming what it expected.  Usage: selftest.py"""
import json
import math
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPORT = Path(__file__).resolve().parent / "report.py"
GONOGO = Path(__file__).resolve().parents[2] / "go-no-go" / "scripts" / "gonogo.py"
INF = math.inf


def run_report(d, *args):
    out = subprocess.run([sys.executable, str(REPORT), "--registry", str(d / "registry.json"), *args],
                         capture_output=True, text=True)
    assert out.returncode == 0, f"report.py failed: {out.stderr}"
    return out.stdout


def row(text, run_id):
    """the table row of run_id as {column header: cell}"""
    lines = text.splitlines()
    header = next(l for l in lines if l.startswith("| Run "))
    cols = [c.strip() for c in header.strip("|").split("|")]
    for line in lines:
        if line.startswith(f"| {run_id}"):
            return dict(zip(cols, (c.strip() for c in line.strip("|").split("|"))))
    raise AssertionError(f"no row for {run_id} in:\n{text}")


def check_criterion_verdict():
    """known answers for report.criterion_verdict(value, op, threshold)"""
    sys.path.insert(0, str(REPORT.parent))
    from report import criterion_verdict
    cases = [
        # finished value against a fixed threshold
        ((3, 3), "<=", (5, 5), "met"), ((5, 5), "<=", (5, 5), "met"), ((6, 6), "<=", (5, 5), "failed"),
        ((4, 4), "<", (5, 5), "met"), ((5, 5), "<", (5, 5), "failed"),
        ((7, 7), ">", (5, 5), "met"), ((5, 5), ">=", (5, 5), "met"), ((5, 5), ">", (5, 5), "failed"),
        # a running count, which can only grow
        ((3, INF), "<=", (5, 5), "open"), ((5, INF), "<=", (5, 5), "open"), ((6, INF), "<=", (5, 5), "failed"),
        ((5, INF), "<", (5, 5), "failed"), ((6, INF), ">", (5, 5), "met"), ((5, INF), ">", (5, 5), "open"),
        ((5, INF), ">=", (5, 5), "met"),
        # a value not known at all decides nothing
        ((-INF, INF), "<=", (5, 5), "open"), ((-INF, INF), ">", (5, 5), "open"),
        # a threshold that is itself an interval (a factor of a reference still running)
        ((3, 3), "<=", (3, INF), "met"), ((3, 3), "<=", (2.5, INF), "open"), ((2, 2), ">=", (3, INF), "failed"),
        ((7, 7), ">", (5, INF), "open"), ((7, 7), ">", (7, INF), "failed"), ((4, 8), "<=", (5, 6), "open"),
    ]
    wrong = [(v, op, t, want, got) for v, op, t, want in cases
             if (got := criterion_verdict(v, op, t)) != want]
    assert not wrong, "criterion_verdict: " + "; ".join(
        f"{v} {op} {t} should be {want}, got {got!r}" for v, op, t, want, got in wrong)


def run_gonogo(d, *args, ok=True):
    out = subprocess.run([sys.executable, str(GONOGO), "--registry", str(d / "registry.json"), *args],
                         capture_output=True, text=True)
    assert (out.returncode == 0) == ok, f"gonogo.py {args}: exit {out.returncode}: {out.stderr}"
    return out.stdout if ok else out.stderr


def plan_line(text, fid):
    return next((l for l in text.splitlines() if l.startswith(f"- **{fid}**")), "")


def check_plans():
    """go/no-go plans: verdicts at the head of the report, the freeze, amendments, decisions"""
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        fam = {"id": "g", "question": "Does the new rule halve the tree?", "program": "sleep",
               "contrast": ["rule"], "ignore": ["arg1"], "done_regex": "^finished",
               "measures": [{"name": "time", "from": "elapsed", "better": "lower"},
                            {"name": "nodes", "regex": r"^(\d+) nodes", "grows": True, "better": "lower"}]}
        other = {"id": "h", "question": "Unplanned question", "program": "sleep", "contrast": ["rule"],
                 "measures": [{"name": "nodes", "regex": r"^(\d+) nodes", "better": "lower"}]}
        log = d / "C1.log"
        log.write_text("30 nodes\n")
        live = subprocess.Popen(["sleep", "60"])
        time.sleep(0.5)
        cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(live.pid)],
                             capture_output=True, text=True).stdout.strip()
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        reg = {"families": [fam, other], "runs": [
            {"id": "R0", "family": "g", "params": {"rule": "old"}, "recorded": {"nodes": 100, "time": 1000},
             "source": "earlier", "started": "2026-01-01T00:00:00"},
            {"id": "C1", "family": "g", "pid": live.pid, "command": cmd, "params": {"rule": "new"},
             "log": str(log), "started": now},
            {"id": "H0", "family": "h", "params": {"rule": "a"}, "recorded": {"nodes": 1}, "source": "x",
             "started": "2026-01-01T00:00:00"},
            {"id": "H1", "family": "h", "pid": live.pid, "command": cmd, "params": {"rule": "b"},
             "log": str(log), "started": now}]}
        (d / "registry.json").write_text(json.dumps(reg))
        try:
            # propose: decided by 1 x the reference time (1000 s); a 2x ratio needs triplicates,
            # and the reference has one run, so 3 x 1000 s + 2 reruns x 1000 s = 1.39 h -> 1.5
            prop = run_gonogo(d, "propose", "--family", "g", "--failure", "nodes > 1 * ref",
                              "--success", "nodes <= 0.5 * ref")
            assert "Proposed budget: 1.5 run-hours" in prop, f"wrong proposal:\n{prop}"
            # contradictory, unknown-measure and unit-less plans are refused
            err = run_gonogo(d, "set", "--family", "g", "--success", "nodes <= 0.8 * ref",
                             "--failure", "nodes > 0.5 * ref", "--run-hours", "2", ok=False)
            assert "can meet both" in err, err
            err = run_gonogo(d, "set", "--family", "g", "--success", "leaves <= 3",
                             "--failure", "nodes > 1 * ref", "--run-hours", "2", ok=False)
            assert "no measure 'leaves'" in err, err
            err = run_gonogo(d, "set", "--family", "g", "--success", "time <= 20",
                             "--failure", "nodes > 1 * ref", "--run-hours", "2", ok=False)
            assert "give a unit" in err, err
            run_gonogo(d, "set", "--family", "g", "--success", "nodes <= 0.5 * ref", "--success", "finishes",
                       "--failure", "nodes > 1 * ref", "--run-hours", "2")
            out = run_report(d)
            assert out.index("**Go/no-go**") < out.index("### "), "the go/no-go summary must come first"
            g = plan_line(out, "g")
            assert "open" in g and "success: nodes <= 0.5 × ref, finishes" in g and "set while 1 run(s)" in g, g
            assert "Running with no go/no-go plan: h." in out, "the unplanned running family is not named"
            # 60 nodes, still running: success is out of reach but failure is not yet decided
            log.write_text("60 nodes\n")
            assert plan_line(run_report(d), "g").startswith("- **g**: open"), "60 of 100 cannot decide failure"
            # 120 nodes while running: more than the reference, decided before the run ends
            log.write_text("120 nodes\n")
            g = plan_line(run_report(d), "g")
            assert g.startswith("- **g**: failure (C1: nodes ≥ 120 vs > 1 × ref = 100) †") and "decision due" in g, g
            # the plan is frozen once a run has used the budget
            err = run_gonogo(d, "set", "--family", "g", "--success", "nodes <= 0.6 * ref",
                             "--failure", "nodes > 1 * ref", "--run-hours", "2", ok=False)
            assert "frozen" in err, err
            run_gonogo(d, "amend", "--family", "g", "--reason", "test", "--run-hours", "0.00001")
            log.write_text("60 nodes\n")
            g = plan_line(run_report(d), "g")
            assert g.startswith("- **g**: budget spent, undecided") and "**budget spent**" in g and "amended 1×" in g, g
        finally:
            live.kill()
            live.wait()
        # finished at 40 nodes: success, on one run (ratio 2.5 < 10)
        log.write_text("40 nodes\nfinished\n")
        g = plan_line(run_report(d, "--all"), "g")
        assert g.startswith("- **g**: success (C1:") and " † " in g and "decision due" in g, g
        # finished at 70: neither criterion holds
        log.write_text("70 nodes\nfinished\n")
        out = run_report(d, "--all")
        assert plan_line(out, "g").startswith("- **g**: neither"), plan_line(out, "g")
        run_report(d)   # shown once in its final state ...
        out = run_report(d)
        assert "Decision still due on retired or closed families: g." in out, f"retired, still undecided:\n{out}"
        run_gonogo(d, "decide", "--family", "g", "--outcome", "adopt")
        g = plan_line(run_report(d, "--all"), "g")
        assert "adopted" in g and "against the plan's verdict (neither)" in g, g
        assert "Decision still due" not in run_report(d), "a decided family is no longer due"
        err = run_gonogo(d, "amend", "--family", "g", "--reason", "late", "--run-hours", "3", ok=False)
        assert "decided" in err, err
        # several candidates: one halves the tree, one doubles it.  "any" adopts the first;
        # "all" (the method must work on every instance) tables it on the second
        reg = json.loads((d / "registry.json").read_text())
        for fid in ("kany", "kall"):
            reg["families"].append({"id": fid, "question": f"{fid}?", "contrast": ["rule"],
                                    "measures": [{"name": "nodes", "regex": r"(\d+)", "better": "lower"}]})
            for rid, rule, n in (("0", "old", 100), ("1", "a", 40), ("2", "b", 200)):
                reg["runs"].append({"id": fid + rid, "family": fid, "params": {"rule": rule},
                                    "recorded": {"nodes": n}, "source": "test", "started": f"2026-01-0{int(rid) + 1}T00:00:00"})
        (d / "registry.json").write_text(json.dumps(reg))
        for fid, req in (("kany", "any"), ("kall", "all")):
            run_gonogo(d, "set", "--family", fid, "--success", "nodes <= 0.5 * ref", "--failure", "nodes > 1 * ref",
                       "--run-hours", "1", "--require", req)
        out = run_report(d, "--all")
        assert plan_line(out, "kany").startswith("- **kany**: success (kany1:"), plan_line(out, "kany")
        assert plan_line(out, "kall").startswith("- **kall**: failure (kall2:"), plan_line(out, "kall")
        # a plan the user decided has no budget: the reason is required, it cannot sit beside a
        # budget, the report says "no budget" and never "budget spent", and amend swaps the two
        reg = json.loads((d / "registry.json").read_text())
        reg["families"].append({"id": "free", "question": "free?", "contrast": ["rule"],
                                "measures": [{"name": "hits", "regex": r"(\d+)", "better": "higher"}]})
        reg["runs"].append({"id": "free0", "family": "free", "params": {"rule": "x"},
                            "recorded": {"hits": 12}, "source": "test", "started": "2026-01-01T00:00:00"})
        (d / "registry.json").write_text(json.dumps(reg))
        base = ("set", "--family", "free", "--success", "hits >= 10", "--failure", "hits <= 0",
                "--include-reference")
        err = run_gonogo(d, *base, ok=False)
        assert "--no-budget REASON" in err, err
        err = run_gonogo(d, *base, "--no-budget", "free compute", "--run-hours", "2", ok=False)
        assert "cannot be combined" in err, err
        err = run_gonogo(d, *base, "--no-budget", " ", ok=False)
        assert "needs the reason" in err, err
        shown = run_gonogo(d, *base, "--no-budget", "runs on a free server")
        assert "Budget: none (runs on a free server)" in shown, shown
        f = plan_line(run_report(d, "--all"), "free")
        assert f.startswith("- **free**: success (free0:") and "no budget" in f and "budget spent" not in f, f
        shown = run_gonogo(d, "amend", "--family", "free", "--reason", "moved to the laptop", "--run-hours", "2")
        assert "Budget: 2 run-hours" in shown, shown
        plan = next(x for x in json.loads((d / "registry.json").read_text())["families"] if x["id"] == "free")["plan"]
        assert "no_budget" not in plan and plan["amendments"][-1]["previous"]["no_budget"] == "runs on a free server", plan
        shown = run_gonogo(d, "amend", "--family", "free", "--reason", "back on the server", "--no-budget", "free again")
        assert "Budget: none (free again)" in shown, shown
        plan = next(x for x in json.loads((d / "registry.json").read_text())["families"] if x["id"] == "free")["plan"]
        assert plan["budget"] == {} and plan["amendments"][-1]["previous"]["budget"] == {"run_hours": 2.0}, plan
        # a hand-written empty budget without a reason is refused by the checker
        reg = json.loads((d / "registry.json").read_text())
        next(x for x in reg["families"] if x["id"] == "free")["plan"].pop("no_budget")
        (d / "registry.json").write_text(json.dumps(reg))
        chk = subprocess.run([sys.executable, str(REPORT), "--registry", str(d / "registry.json"), "check"],
                             capture_output=True, text=True)
        assert chk.returncode != 0 and "no_budget gives the reason" in chk.stderr, chk.stderr


def main():
    check_criterion_verdict()
    check_plans()
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        fam = {"id": "f", "question": "Does the new rule shrink the tree?", "program": "sleep",
               "contrast": ["rule"], "ignore": ["arg1"], "done_regex": "^finished",
               "measures": [{"name": "nodes", "regex": r"^(\d+) nodes", "grows": True, "better": "lower"},
                            {"name": "bound", "regex": r"bound ([0-9.]+)", "better": "higher"}]}
        logB = d / "B.log"
        logB.write_text("10 nodes bound 0.5\n150 nodes bound 0.7\nfinished\n")
        logC = d / "C.log"
        logC.write_text("50 nodes bound 0.6\n")
        live = subprocess.Popen(["sleep", "60"])
        time.sleep(0.5)
        cmd = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(live.pid)],
                             capture_output=True, text=True).stdout.strip()
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        reg = {"families": [fam], "runs": [
            {"id": "A", "family": "f", "params": {"rule": "old"}, "recorded": {"nodes": 100, "bound": 0.65},
             "source": "earlier run", "started": "2026-01-01T00:00:00"},
            {"id": "B", "family": "f", "command": "sleep 1 --rule new --x 2", "log": str(logB),
             "started": "2026-01-02T00:00:00"},
            {"id": "C", "family": "f", "pid": live.pid, "command": cmd, "params": {"rule": "newer"},
             "log": str(logC), "started": now}]}
        (d / "registry.json").write_text(json.dumps(reg))
        try:
            out = run_report(d)
            # B differs from A in x as well as the contrast: a confound must be named
            assert "confounded" in out and "x" in out.split("confounded")[0].split("differ in")[-1], \
                "the x difference is not reported as a confound"
            # C is running with >= 50 nodes, so A's 100 is only the best of the finished rows
            assert row(out, "A")["nodes"].endswith("◂"), "A should lead (finished), undecided while C runs"
            assert row(out, "C")["nodes"].startswith("≥ 50"), "C's node count is a lower bound"
            assert "✓" not in row(out, "A")["nodes"], "A cannot be decided while C could finish below it"
            # bound is not a growing measure: C's 0.6 is a snapshot and decides nothing
            assert "✓" not in row(out, "A")["bound"] + row(out, "B")["bound"], "no decided best bound while C runs"
        finally:
            live.kill()
            live.wait()
        # C stopped without finishing: its 50 is still only a lower bound, so A is still undecided
        out = run_report(d)
        assert row(out, "C")["Status"].startswith("stopped") and "✓" not in row(out, "A")["nodes"], \
            "a stopped run's count is a lower bound; A must stay undecided"
        # C finishes at 120: A (100) is now the decided best, from single runs by a ratio < 10
        logC.write_text("50 nodes bound 0.6\n120 nodes bound 0.9\nfinished\n")
        out = run_report(d)
        assert row(out, "A")["nodes"] == "**100** ✓ †", f"A should be decided with the single-run caveat: {row(out, 'A')}"
        assert row(out, "C")["bound"].startswith("**0.9**"), "C has the highest bound, decided"
        # a declared minor difference: no column, no confound warning, one "Also differs" line
        reg = json.loads((d / "registry.json").read_text())
        reg["families"][0]["minor"] = ["x"]
        (d / "registry.json").write_text(json.dumps(reg))
        out = run_report(d)
        assert "confounded" not in out and "x" not in row(out, "A"), "a minor parameter got a column or a warning"
        assert "Also differs: x (A —; B 2)." in out, f"no Also-differs line for x:\n{out}"
        # triplicates: three seeds of one setting become one row with n = 3 and no caveat
        reg["families"][0]["seed_param"] = "seed"
        reg["runs"] = [r for r in reg["runs"] if r["id"] == "C"]
        for i, n in enumerate((10, 12, 11)):
            reg["runs"].append({"id": f"D{i}", "family": "f", "params": {"rule": "old", "seed": str(i)},
                                "recorded": {"nodes": n, "bound": 0.1}, "source": "test",
                                "started": "2026-01-01T00:00:00"})
        (d / "registry.json").write_text(json.dumps(reg))
        out = run_report(d)
        drow = row(out, "D0+D1+D2")
        assert drow["Status"] == "recorded, 3 runs" and drow["nodes"].startswith("**11 [10–12]**") and "†" not in drow["nodes"], \
            f"replicates should merge to median 11, n = 3, no caveat: {drow}"
        # every run has ended and that state was just shown: the next report retires the family
        heading = "### Does the new rule shrink the tree?"
        out = run_report(d)
        assert heading not in out and "Retired" in out and ": f." in out, f"f should be retired:\n{out}"
        assert json.loads((d / "registry.json").read_text())["families"][0]["last_reported"]["state"], \
            "the registry should record the reported final state"
        for args in (("--all",), ("--family", "f"), ("--since", "today")):
            assert heading in run_report(d, *args), f"{args} should show the retired family"
        assert heading not in run_report(d, "--since", "2099-01-01"), "--since in the future shows nothing"
        bad = subprocess.run([sys.executable, str(REPORT), "--registry", str(d / "registry.json"),
                              "--family", "nope"], capture_output=True, text=True)
        assert bad.returncode != 0 and "no such family" in bad.stderr, "an unknown --family must fail"
        # a changed final state (a run's log grew) is shown once more
        logC.write_text(logC.read_text() + "130 nodes bound 0.95\nfinished\n")
        assert heading in run_report(d), "a changed final state should be reported again"
        assert heading not in run_report(d), "and then retired again"
        # a parameter cannot be both the contrast and minor
        bad_reg = json.loads((d / "registry.json").read_text())
        bad_reg["families"][0]["minor"] = ["rule"]
        (d / "registry.json").write_text(json.dumps(bad_reg))
        bad = subprocess.run([sys.executable, str(REPORT), "--registry", str(d / "registry.json")],
                             capture_output=True, text=True)
        assert bad.returncode != 0 and "both contrast and minor" in bad.stderr, "contrast and minor overlap must fail"
        (d / "registry.json").write_text(json.dumps(reg))
        # a broken registry hard-fails
        reg["runs"].append({"id": "E", "family": "nope", "params": {}, "recorded": {}, "source": "x"})
        (d / "registry.json").write_text(json.dumps(reg))
        bad = subprocess.run([sys.executable, str(REPORT), "--registry", str(d / "registry.json")],
                             capture_output=True, text=True)
        assert bad.returncode != 0 and "unknown family" in bad.stderr, "an unknown family must stop the report"
    print("selftest: all checks pass")


if __name__ == "__main__":
    main()
