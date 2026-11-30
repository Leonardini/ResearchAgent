---
name: go-no-go
description: Before a family of computational experiments starts, agree with the user what result would make the idea a success worth adopting into the workflow, what would make it a failure to table, and a budget for finding out (run-hours, sometimes a memory cap), proposing numbers derived from the reference run when the user has none. The plan is stored with the family in the experiment-reporter's registry, frozen once runs use its budget, and judged at the start of every report, so each report opens with one line per family saying success, failure, neither or open, how much budget is spent, and whether an adopt-or-table decision is due. Use this whenever a new experiment family or benchmark comparison is about to start, when the user asks for a stopping rule, stopping criterion, go/no-go, success criterion, kill criterion or budget for an experiment ("how long should we give this", "when do we give up on this", "what would make this worth it"), when a report shows a running family with no plan, and when a plan's verdict says a decision is due. For triaging whether a research idea is worth doing at all, before any experiment is designed, the research plugin's pre-register skill is the one to use.
---

# Go-No-Go

This skill sets the terms on which an experiment family will be judged, before its results
come in. A family is one question, as the experiment-reporter defines it ("do 2×2 minors at
the root shrink the R(3,7) m = 68 tree?"). Its plan says three things:

- **success**: what result would make the idea worth adopting into the overall workflow;
- **failure**: what result would make it worth tabling;
- **budget**: how much compute the trial may take, usually in run-hours and sometimes as a
  memory cap.

Writing these down first prevents the usual drift, where the bar moves to fit the result or a
trial runs on because it might yet come good. The plan is stored on the family in the
experiment-reporter's registry (`experiments/registry.json`). `report.py` judges it at the
start of every report, so the verdict is computed from the runs, not recalled.

`scripts/gonogo.py` writes and reads plans. It imports the experiment-reporter's `report.py`
and needs that skill installed beside it.

## When to set a plan

- **When a new family is set up**, before its first run is launched. This is the default
  moment: ask for the plan in the same exchange as the family's measures.
- **When a report lists "Running with no go/no-go plan"**, ask whether the user wants one.
  A plan set while runs are going is still useful, and the report marks it as set mid-run.
- **When the user asks** for a stopping rule, a budget, or "when do we give up on this".

Not every family needs a plan. A diagnostic question ("why do node 69's multipliers fail the
exact check?") has no idea to adopt or table, so ask once and accept "no".

## Setting a plan

1. **Make sure the family exists and has the measures the criteria need.** A criterion can
   only use a measure the family declares. If the user's success condition is "it closes", the
   family needs a `done_regex`. If it is about nodes, it needs a nodes measure. Set these up
   with the experiment-reporter first (`references/registry.md` there).
2. **Ask for success first, then failure.** Ask in the user's terms:
   - "What result would make you adopt this, and what would adopting mean concretely?" For
     example, make `--minor-rounds 10` the default in the root sequence.
   - "What result would make you table it?"

   The two need not meet. A gap between them is a real third outcome, **neither**: a
   modest gain not worth the complexity, which the user may also table. Point out the gap if
   the user has not meant one.
3. **When the user has no numbers, propose them and say they are proposals.** Base them on the
   reference row and the question:
   - a speed-up worth adopting is usually a ratio. Under the user's triplicate rule a ratio
     below 10× needs three runs a side, so name the ratio and the replicates together;
   - failure is often "no better than the reference" (`nodes > 1 * ref`) or a time beyond
     which the idea is not useful in practice;
   - for "does it close?" questions, success is `finishes`, and failure is a time or node
     count after which closing would not matter.
4. **Decide how the candidates combine.** If the question is which setting wins, success on
   any candidate is enough (`--require any`, the default). If the question is whether a method
   works on every instance, every candidate must succeed and one failure tables it
   (`--require all`). Where the reference row is one of the instances rather than a baseline,
   add `--include-reference`. `--subject k=v` restricts the candidates to the rows with that
   parameter value.
5. **Propose the budget.** Run `gonogo.py propose` with the criteria. It derives the budget
   from the reference row as follows:
   - **Horizon.** The time by which a candidate run is certainly decided: when it passes the
     failure threshold, with run time assumed proportional to the measure bounded.
   - **Run-hours.** The horizon times the number of runs. Ratio criteria require
     triplicates, and the reference is rerun to make three. The result is rounded up to the
     half hour.
   - **Memory cap.** If the family has a peak-memory measure, 1.5 × the reference peak. It
     warns if the runs together would exceed the registry's memory limit.

   Show the derivation lines to the user. The budget counts **run-hours summed over the
   family's runs**: three one-hour seeds in parallel spend three run-hours.

   **The user may decide the trial has no budget**, for example because it runs on a machine
   whose time is free, or because its results come back by hand as recorded runs (which cost
   nothing against a budget anyway). Then write `--no-budget "<their reason>"` instead of
   `--run-hours`/`--rss-gb`. Never invent a ceiling that nobody holds to satisfy the script.
6. **Read the plan back in plain words and get a yes before writing it.** For example:
   "Success: m68 with minors finishes with at most half the reference's nodes, in triplicate.
   Failure: more nodes than the reference. Budget: 4 run-hours, 6 GB per run. Adopting means
   minor rounds become the default." Then write it:

```sh
python3 <skill-dir>/scripts/gonogo.py set --family r37-minors \
    --success "nodes <= 0.5 * ref" --success finishes --failure "nodes > 1 * ref" \
    --run-hours 4 --rss-gb 6 --adopt "minor rounds 10 become the root-sequence default" \
    --table "drop 2x2 minors from the root sequence"
```

A criterion is `measure op value`, with op one of `<=`, `<`, `>=`, `>`. The value is a number,
a factor of the reference (`0.5 * ref`), or for an elapsed-time measure a time with its unit
(`2h`, `90min`, `300s`). `finishes` is a success criterion meaning the run printed the family's
done line. All success criteria must hold. Any one failure criterion is enough. The script
refuses a plan where one value could meet both.

## The plan is frozen once runs use it

`set` can rewrite a plan only until a run counts against its budget, meaning a run that was
going when the plan was set or started after it. From then on, changes go through `amend`,
which keeps the previous values with the reason and the number of runs seen so far:

```sh
python3 <skill-dir>/scripts/gonogo.py amend --family r37-minors --run-hours 8 \
    --reason "the reference was rerun twice for triplicates, not budgeted"
```

Amend only for a reason that does not come from the results: a budgeting mistake, a
measure that turned out to be mislogged, or the user's explicit wish. If the user wants to move
a threshold after seeing data, do it, because it is their call, but say plainly that the plan
is being changed after the results, and put that in the reason. Every report shows "amended
N×", and `gonogo.py show` lists each amendment. Never edit the registry by hand to change a
plan.

## Reading the verdict

`report.py` opens every report with one line per family shown:

```
**Go/no-go** (verdicts against each family's plan; the plans in full: `gonogo.py show`)
- **r37-minors**: failure (m68-minors10: nodes ≥ 1,310 vs > 1 × ref = 1,204) † · budget 1.2 of 4 run-h (30%) · **decision due: adopt or table**
- **e36-m39**: open — success: finishes; failure: time > 2.0 h · budget 3.4 of 4 run-h (85%) · budget 80% used
- Running with no go/no-go plan: root-revisit.
```

The verdicts use the reporter's intervals, so they claim no more than the runs show:

- **open**: not decided. A running count is only a lower bound, so failure ("more than X")
  can be decided while a run is still going, but success ("at most X") waits for the run to
  finish.
- **success**: every success criterion holds on a candidate (or on all of them, under
  `--require all`).
- **failure**: a failure criterion holds.
- **neither**: success is out of reach and no failure criterion holds; the result falls in
  the gap between the two.
- **conflict**: both hold on one run, through different measures (fewer nodes but slower).
  The plan did not foresee this, and the user decides.
- **budget spent, undecided**: the run-hours are used up and nothing is decided. By the plan,
  the trial stops here.
- **†**: the verdict rests on a ratio to the reference from fewer than three runs a side, by
  less than the family's category ratio. By the triplicate rule this is one run, not a
  measurement, so report it as "failed on one run".

## When a decision is due

When the line says **decision due**, put the decision to the user in one or two sentences:
the verdict, the evidence the line gives, and what adopting or tabling means from the plan.
The plan sets the terms, but the decision belongs to the user. Then record it:

```sh
python3 <skill-dir>/scripts/gonogo.py decide --family r37-minors --outcome table \
    --note "minors cost more nodes than they save at m = 68"
```

The decision is stored with the verdict it was taken on. If the user adopts on a verdict other
than success, or tables on a success, every later report says "against the plan's verdict".
Record the decision that way rather than amending the plan to fit it. A decided plan can no
longer be amended. A new question needs a new family.

If the outcome is to adopt, carrying it out (changing a default, a launcher, a paper's method
section) is ordinary work for the project, done as the user directs.

## Commands

| Command | Does |
|---|---|
| `gonogo.py set --family F --success C … --failure C … (--run-hours H [--rss-gb G] \| --no-budget REASON) [--require any\|all] [--include-reference] [--subject k=v] [--adopt T] [--table T]` | writes the plan (refused once frozen) |
| `gonogo.py amend --family F --reason T [options of set]` | changes a frozen plan and records the change |
| `gonogo.py propose --family F [--success C …] [--failure C …] [--settings N]` | derives a budget from the reference row |
| `gonogo.py decide --family F --outcome adopt\|table [--note T]` | records the user's decision |
| `gonogo.py show [--family F]` | prints the plans in full with their verdicts |

All take `--registry PATH`; otherwise the registry is found upwards from the current directory.
The plan's format is in the experiment-reporter's `references/registry.md` (section "Plan").
`report.py`'s self-test (`experiment-reporter/scripts/selftest.py`) covers both skills.
