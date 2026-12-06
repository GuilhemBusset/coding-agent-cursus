"""P01 model: EV linehaul scheduling and charging, as a MILP on HiGHS via highspy.

The problem (PROBLEM.md) couples three decisions: which truck covers each leg (or cancel
it), how each truck sequences its legs, and when, where and on which charger it charges.
The independent checker (p01_checker.py) is the judge; this model follows its semantics.

Formulation
-----------
Sequencing. Each truck's day is a unit flow through a graph with a source S (home at
00:00), one node per leg it can drive, and a sink E (home at 24:00). An arc (i, j) means
"j right after i": the truck deadheads from where i ends to j's origin and must arrive by
j's start (or reach home by 24:00 when j is E). Arcs only go forward in time, so a path
visits its legs in start order, exactly as the checker replays them. Arcs and legs that
would drive during a maintenance window are left out. x[v, t] (leg t on truck v) and the
arc flows y are binary.

Waits. Each arc fixes the wait that follows it: at the head's origin depot, from the
arrival until the head's start (until 24:00 for E). A slot is chargeable on that arc only
if it lies wholly inside the wait and outside maintenance, which is rule 4's
charging-window. So w[v, s, d], the sum of y over the arcs whose wait covers slot s at depot
d, is 1 exactly when truck v waits through slot s at depot d.

Charging. z[v, s, d, k] (binary) says truck v charges in slot s at depot d on charger k,
with z <= w and at most one z per truck and slot. Its energy is
0 <= kwh <= min(max_charge_kw, kW of k at d) x 0.5 h x z. Per depot, slot and charger type,
the z sum is at most the charger count (charger-capacity).

State of charge. SoC is tracked at the 49 slot boundaries. Inside one slot a truck either
charges (the whole slot is a wait) or only drives and waits, so SoC is monotone within a
slot, and its extremes after every event are the boundary values. A drive's energy counts at
the boundary that closes the slot where the drive ends (the checker applies it at the drive's
end), and a charge counts at its slot's end. min_soc <= SoC <= max_soc at every boundary is
then the checker's soc contract, plus SoC at 24:00 >= initial SoC.

Objective. Cancellation penalties, deadhead minutes (a fixed cost per arc) and every kWh
charged at the slot's tariff plus degradation.
"""

import csv
import json
import math
from pathlib import Path

import highspy

DATA_DIR = Path(__file__).parent / "data"

SLOT = 30
DAY = 24 * 60
N_SLOTS = DAY // SLOT
SLOTS = [n * SLOT for n in range(N_SLOTS)]  # slot starts: 00:00, 00:30, ..., 23:30
CHARGERS = ("slow", "fast")
TOL = 1e-6


def parse_time(value):
    """Minutes after midnight for 'HH:MM' (00:00..24:00), or None for an empty cell."""
    value = value.strip()
    if not value:
        return None
    hours, mins = value.split(":")
    return int(hours) * 60 + int(mins)


def hhmm(minute):
    minute = int(round(minute))
    return f"{minute // 60:02d}:{minute % 60:02d}"


def _rows(data_dir, name):
    with (Path(data_dir) / name).open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def load_data(data_dir=DATA_DIR):
    """Read the instance into plain dicts (times in minutes after midnight)."""
    params = {r["parameter"]: float(r["value"]) for r in _rows(data_dir, "parameters.csv")}
    trips = {
        r["trip_id"]: {
            "origin": r["origin_depot"], "destination": r["destination_depot"],
            "start": parse_time(r["start_time"]), "end": parse_time(r["end_time"]),
            "energy": float(r["energy_kwh"]), "penalty": float(r["cancel_penalty"]),
        }
        for r in _rows(data_dir, "trips.csv")
    }
    vehicles = {
        r["vehicle_id"]: {
            "home": r["home_depot"], "min_soc": float(r["min_soc_kwh"]),
            "initial_soc": float(r["initial_soc_kwh"]), "max_soc": float(r["max_soc_kwh"]),
            "max_charge_kw": float(r["max_charge_kw"]),
            "maintenance": (
                (parse_time(r["maintenance_start"]), parse_time(r["maintenance_end"]))
                if r["maintenance_start"].strip() else None
            ),
        }
        for r in _rows(data_dir, "vehicles.csv")
    }
    depots = {
        r["depot"]: {
            "count": {k: int(r["chargers_" + k]) for k in CHARGERS},
            "kw": {k: float(r[k + "_kw"]) for k in CHARGERS},
        }
        for r in _rows(data_dir, "depots.csv")
    }
    deadhead = {
        (r["from_depot"], r["to_depot"]): (float(r["minutes"]), float(r["energy_kwh"]))
        for r in _rows(data_dir, "deadhead_minutes.csv")
    }
    tariffs = [
        (parse_time(r["start_time"]), parse_time(r["end_time"]), float(r["price_per_kwh"]))
        for r in _rows(data_dir, "tariff_blocks.csv")
    ]
    return {
        "trips": trips, "vehicles": vehicles, "depots": depots, "deadhead": deadhead,
        "tariffs": tariffs,
        "deadhead_cost_per_minute": params["deadhead_cost_per_minute"],
        "degradation_cost_per_kwh": params["degradation_cost_per_kwh"],
    }


def price_at(data, slot_start):
    """Tariff price of the block containing a slot start (as the checker reads it)."""
    minute = min(slot_start, DAY - 1)
    return next(price for start, end, price in data["tariffs"] if start <= minute < end)


def _overlaps(start, end, window):
    """True if [start, end) is non-empty and meets the maintenance window."""
    return window is not None and end > start and start < window[1] and end > window[0]


def _boundary(minute):
    """Index of the slot boundary that closes the slot in which an event at `minute` lands."""
    return max(1, math.ceil(minute / SLOT - 1e-9))


def contract_status(model_status, has_solution):
    """Translate a HiGHS model status into 'optimal', 'feasible' or 'no_solution'.

    A proven optimum is 'optimal'. A stop on the time limit with an incumbent is
    'feasible', never 'optimal'. No primal solution is 'no_solution', whatever the status.
    """
    if not has_solution:
        return "no_solution"
    if model_status == highspy.HighsModelStatus.kOptimal:
        return "optimal"
    return "feasible"


def _build_arcs(data, vid):
    """The arcs of one truck's day graph, each with its deadhead and its chargeable wait.

    Each arc is a dict: tail and head (a trip ID, 'S' or 'E'), dh_minutes, dh_energy,
    arrival (minute the deadhead ends), wait_depot, and slots, the slot starts whose whole
    30-minute slot lies in the wait [arrival, head start) and outside maintenance.
    """
    vehicle = data["vehicles"][vid]
    trips = data["trips"]
    maint = vehicle["maintenance"]
    legs = [tid for tid, trip in trips.items() if not _overlaps(trip["start"], trip["end"], maint)]
    arcs = []
    for i in ["S", *legs]:
        from_depot, ready = (vehicle["home"], 0) if i == "S" else (trips[i]["destination"], trips[i]["end"])
        for j in [*legs, "E"]:
            if i == j:
                continue
            to_depot, need = (vehicle["home"], DAY) if j == "E" else (trips[j]["origin"], trips[j]["start"])
            if j != "E" and i != "S" and trips[j]["start"] < trips[i]["end"]:
                continue
            dh_minutes, dh_energy = data["deadhead"][from_depot, to_depot]
            arrival = ready + dh_minutes
            if arrival > need or _overlaps(ready, arrival, maint):
                continue
            slots = [s for s in SLOTS
                     if arrival <= s and s + SLOT <= need and not _overlaps(s, s + SLOT, maint)]
            arcs.append({"tail": i, "head": j, "dh_minutes": dh_minutes, "dh_energy": dh_energy,
                         "arrival": arrival, "wait_depot": to_depot, "slots": slots})
    return arcs


def solve(data_dir=DATA_DIR, time_limit=120.0):
    """Solve the instance in data_dir and return a JSON-serialisable solution dict."""
    data = load_data(data_dir)
    trips, vehicles, depots = data["trips"], data["vehicles"], data["depots"]
    rate = data["deadhead_cost_per_minute"]
    wear = data["degradation_cost_per_kwh"]

    h = highspy.Highs()
    h.setOptionValue("output_flag", False)
    h.setOptionValue("time_limit", float(time_limit))
    h.setOptionValue("mip_rel_gap", 0.0)

    cost = []  # (variable, coefficient)
    cancel = {tid: h.addBinary() for tid in trips}
    cost += [(cancel[tid], trip["penalty"]) for tid, trip in trips.items()]

    x = {}             # (vid, trip) -> binary: truck covers the leg
    occupancy = {}     # (depot, slot, kind) -> z binaries, for charger capacity
    charge_vars = []   # (vid, slot, kind, kwh variable), to write the plan
    start = {}         # variable -> value of the all-cancel starting plan

    for vid, vehicle in vehicles.items():
        arcs = _build_arcs(data, vid)
        incoming, outgoing = {}, {}
        y = []
        for idx, a in enumerate(arcs):
            var = h.addBinary()
            y.append(var)
            incoming.setdefault(a["head"], []).append(idx)
            outgoing.setdefault(a["tail"], []).append(idx)
            if a["dh_minutes"]:
                cost.append((var, a["dh_minutes"] * rate))
            start[var] = 1.0 if (a["tail"], a["head"]) == ("S", "E") else 0.0

        # Flow: one path from S to E; a leg is on the path iff the truck covers it.
        h.addConstr(h.qsum([y[i] for i in outgoing["S"]]) == 1)
        h.addConstr(h.qsum([y[i] for i in incoming["E"]]) == 1)
        for tid in (n for n in incoming if n != "E"):
            x[vid, tid] = h.addBinary()
            start[x[vid, tid]] = 0.0
            h.addConstr(h.qsum([y[i] for i in incoming[tid]]) == x[vid, tid])
            h.addConstr(h.qsum([y[i] for i in outgoing.get(tid, [])]) == x[vid, tid])

        # Drive energy per closing slot boundary: legs at their end, deadheads at arrival.
        drain = {}
        for tid in (n for n in incoming if n != "E"):
            drain.setdefault(_boundary(trips[tid]["end"]), []).append((x[vid, tid], trips[tid]["energy"]))
        for i, a in enumerate(arcs):
            if a["dh_energy"]:
                drain.setdefault(_boundary(a["arrival"]), []).append((y[i], a["dh_energy"]))

        # Charging: waits per (slot, depot) from the arcs, then z/kwh per charger type.
        waits = {}
        for i, a in enumerate(arcs):
            for s in a["slots"]:
                waits.setdefault((s, a["wait_depot"]), []).append(y[i])
        gain = {}
        per_slot = {}
        for (s, depot), ys in waits.items():
            here = h.qsum(ys)
            for k in CHARGERS:
                if depots[depot]["count"][k] <= 0 or depots[depot]["kw"][k] <= 0:
                    continue
                limit = min(depots[depot]["kw"][k], vehicle["max_charge_kw"]) * SLOT / 60
                z = h.addBinary()
                kwh = h.addVariable(lb=0.0, ub=limit)
                start[z] = 0.0
                start[kwh] = 0.0
                h.addConstr(z <= here)
                h.addConstr(kwh <= limit * z)
                occupancy.setdefault((depot, s, k), []).append(z)
                per_slot.setdefault(s, []).append(z)
                gain.setdefault(s // SLOT + 1, []).append(kwh)
                charge_vars.append((vid, s, k, kwh))
                cost.append((kwh, price_at(data, s) + wear))
        for zs in per_slot.values():
            if len(zs) > 1:
                h.addConstr(h.qsum(zs) <= 1)

        # SoC at each slot boundary stays in [min, max] and ends at least at its start.
        soc_prev = None
        for b in range(1, N_SLOTS + 1):
            lb = vehicle["initial_soc"] if b == N_SLOTS else vehicle["min_soc"]
            soc = h.addVariable(lb=lb, ub=vehicle["max_soc"])
            start[soc] = vehicle["initial_soc"]
            delta = [kwh for kwh in gain.get(b, [])] + [-e * var for var, e in drain.get(b, [])]
            previous = vehicle["initial_soc"] if soc_prev is None else soc_prev
            h.addConstr(soc == previous + h.qsum(delta) if delta else soc == previous)
            soc_prev = soc

    for (depot, _s, k), zs in occupancy.items():
        if len(zs) > depots[depot]["count"][k]:
            h.addConstr(h.qsum(zs) <= depots[depot]["count"][k])

    for tid in trips:
        covering = [x[vid, tid] for vid in vehicles if (vid, tid) in x]
        h.addConstr(h.qsum(covering) + cancel[tid] == 1)
        start[cancel[tid]] = 1.0

    h.setObjective(h.qsum([var * coeff for var, coeff in cost]), highspy.ObjSense.kMinimize)

    # Start from the all-cancel plan (always feasible), so a time-limit stop has a plan.
    values = [0.0] * h.getNumCol()
    for var, value in start.items():
        values[var.index] = value
    seed = highspy.HighsSolution()
    seed.col_value = values
    seed.value_valid = True
    h.setSolution(seed)

    h.run()
    model_status = h.getModelStatus()
    has_solution = int(h.getInfo().primal_solution_status) == int(highspy.kSolutionStatusFeasible)
    status = contract_status(model_status, has_solution)
    if not has_solution:
        return {"status": status, "objective": 0.0, "assign": {}, "cancel": {},
                "charge": {}, "solve_seconds": h.getRunTime()}

    values = h.allVariableValues()
    assign = {}
    for (vid, tid), var in x.items():
        assign.setdefault(vid, {})[tid] = values[var.index]
    cancel_out = {tid: values[var.index] for tid, var in cancel.items()}
    charge = {}
    for vid, s, k, kwh in charge_vars:
        if values[kwh.index] > TOL:
            charge.setdefault(vid, []).append({"slot": hhmm(s), "charger": k, "kwh": values[kwh.index]})

    return {"status": status, "objective": objective_of(data, assign, cancel_out, charge),
            "assign": assign, "cancel": cancel_out, "charge": charge,
            "solve_seconds": h.getRunTime()}


def objective_of(data, assign, cancel, charge):
    """The plan's cost from its decisions, as PROBLEM.md defines it."""
    trips = data["trips"]
    rate, wear = data["deadhead_cost_per_minute"], data["degradation_cost_per_kwh"]
    total = sum(trips[tid]["penalty"] * value for tid, value in cancel.items())
    for vid, vehicle in data["vehicles"].items():
        legs = sorted((t for t, v in assign.get(vid, {}).items() if v > 0.5),
                      key=lambda t: (trips[t]["start"], t))
        where = vehicle["home"]
        for tid in legs:
            total += data["deadhead"][where, trips[tid]["origin"]][0] * rate
            where = trips[tid]["destination"]
        if legs:
            total += data["deadhead"][where, vehicle["home"]][0] * rate
    for entries in charge.values():
        for e in entries:
            total += e["kwh"] * (price_at(data, parse_time(e["slot"])) + wear)
    return total


if __name__ == "__main__":
    solution = solve()
    Path(__file__).with_name("solution.json").write_text(json.dumps(solution, indent=1), encoding="utf-8")
    print(f"status {solution['status']}, objective {solution['objective']}; wrote solution.json")
