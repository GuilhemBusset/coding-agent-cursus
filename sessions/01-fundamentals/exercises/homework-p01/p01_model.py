"""P01 model: EV linehaul scheduling and charging, a MILP solved with HiGHS through highspy.

`python p01_model.py` writes solution.json in the format of README.md; prove it with
`uv run python p01_checker.py` and `uv run pytest exercises/homework-p01/p01_contract.py`
(from sessions/01-fundamentals).

Formulation. A truck's day is a path home -> leg -> ... -> leg -> home, because a truck
repositions as soon as a leg ends. An arc (tail -> head) therefore fixes one deadhead and
the wait that follows it: where the truck waits, from when, until when, and so which
30-minute slots lie wholly inside that wait.

Variables
    x[v, arc]         binary      truck v uses the arc
    cancel[leg]       binary      the leg is cancelled
    u[v, slot, d, k]  binary      truck v charges in the slot at depot d on charger type k
    g[v, slot, d, k]  continuous  the kWh it receives there
    room[v, t]        continuous  the SoC above min_soc_kwh at checkpoint t

Constraints, by rule of PROBLEM.md
    coverage          each leg has exactly one arc into it over all trucks, or is cancelled
    sequence          arcs exist only when the deadhead arrives in time; one unit of flow
                      leaves each truck's start and is conserved at every leg
    charging-window   u[v, slot, d, .] <= the arcs of v whose wait at d contains the slot
    charging-power    g <= min(max_charge_kw, charger kW) x 0.5 h x u
    charger-capacity  the trucks on one charger type at one depot in one slot <= its count
    maintenance       no arc into a leg, no deadhead and no slot overlaps the window
    soc               the SoC at a fixed time is linear: initial + kWh charged in the slots
                      ended by then - kWh of the deadheads and legs ended by then. room
                      follows it from checkpoint to checkpoint (the end of every leg and
                      slot, and 24:00) and is bounded by max - min. It also stays at or above
                      zero after the deadhead that follows a leg, and the day ends at or
                      above the initial SoC.

Objective: cancel penalties + (tariff + degradation) per kWh charged + cost per deadhead minute.
"""

import csv
import json
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

import highspy
import numpy as np

DATA_DIR = Path(__file__).parent / "data"

CHARGERS = ("slow", "fast")
SLOT = 30
DAY = 24 * 60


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


def _minutes(value):
    """Minutes after midnight for 'HH:MM' (00:00 to 24:00)."""
    hours, mins = value.split(":")
    return int(hours) * 60 + int(mins)


def _hhmm(minutes):
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def _rows(data_dir, name):
    with (Path(data_dir) / name).open(newline="", encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def _load(data_dir):
    parameters = {r["parameter"]: float(r["value"]) for r in _rows(data_dir, "parameters.csv")}
    tariffs = [
        (_minutes(r["start_time"]), _minutes(r["end_time"]), float(r["price_per_kwh"]))
        for r in _rows(data_dir, "tariff_blocks.csv")
    ]
    return {
        "trips": {
            r["trip_id"]: {
                "origin": r["origin_depot"], "destination": r["destination_depot"],
                "start": _minutes(r["start_time"]), "end": _minutes(r["end_time"]),
                "energy": float(r["energy_kwh"]), "penalty": float(r["cancel_penalty"]),
            }
            for r in _rows(data_dir, "trips.csv")
        },
        "vehicles": {
            r["vehicle_id"]: {
                "home": r["home_depot"], "min_soc": float(r["min_soc_kwh"]),
                "initial_soc": float(r["initial_soc_kwh"]), "max_soc": float(r["max_soc_kwh"]),
                "max_charge_kw": float(r["max_charge_kw"]),
                "maintenance": (
                    (_minutes(r["maintenance_start"]), _minutes(r["maintenance_end"]))
                    if r["maintenance_start"] else None
                ),
            }
            for r in _rows(data_dir, "vehicles.csv")
        },
        "depots": {
            r["depot"]: {
                "count": {k: int(r["chargers_" + k]) for k in CHARGERS},
                "kw": {k: float(r[k + "_kw"]) for k in CHARGERS},
            }
            for r in _rows(data_dir, "depots.csv")
        },
        "deadhead": {
            (r["from_depot"], r["to_depot"]): (int(r["minutes"]), float(r["energy_kwh"]))
            for r in _rows(data_dir, "deadhead_minutes.csv")
        },
        # Price of the tariff block that contains each slot.
        "slot_price": [
            next(price for start, end, price in tariffs if start <= slot * SLOT < end)
            for slot in range(DAY // SLOT)
        ],
        "deadhead_cost_per_minute": parameters["deadhead_cost_per_minute"],
        "degradation_cost_per_kwh": parameters["degradation_cost_per_kwh"],
    }


@dataclass
class _Arc:
    """One step of a truck's day: a deadhead, then a wait at `depot` over [arrival, until)."""

    tail: str | None  # the leg just driven; None at the start of the day
    head: str | None  # the leg driven next; None for the return home
    minutes: int  # deadhead duration
    kwh: float  # deadhead energy
    arrival: int  # when the deadhead ends and the wait starts
    until: int  # when the wait ends: the next leg's start, or 24:00
    depot: str  # where the truck waits
    slots: list[int]  # the slots wholly inside the wait and clear of maintenance
    col: int = -1


def _overlaps(start, end, window):
    """Whether the interval [start, end) has positive length and meets the maintenance window."""
    return window is not None and end > start and start < window[1] and end > window[0]


def _arcs(vehicle, data):
    """Every arc the truck may use: the sequence and maintenance rules are decided here."""
    trips, deadhead = data["trips"], data["deadhead"]
    home, window = vehicle["home"], vehicle["maintenance"]
    drivable = [tid for tid, trip in trips.items() if not _overlaps(trip["start"], trip["end"], window)]
    arcs = []

    def consider(tail, head):
        leave = trips[tail]["end"] if tail else 0
        origin = trips[tail]["destination"] if tail else home
        depot = trips[head]["origin"] if head else home
        until = trips[head]["start"] if head else DAY
        minutes, kwh = deadhead[origin, depot]
        arrival = leave + minutes
        if arrival > until or _overlaps(leave, arrival, window):
            return
        if tail is None and vehicle["initial_soc"] - kwh < vehicle["min_soc"]:
            return  # the first deadhead alone would break the SoC floor
        slots = [
            slot for slot in range(-(-arrival // SLOT), until // SLOT)
            if not _overlaps(slot * SLOT, (slot + 1) * SLOT, window)
        ]
        arcs.append(_Arc(tail, head, minutes, kwh, arrival, until, depot, slots))

    consider(None, None)  # the truck stays at home all day
    for tid in drivable:
        consider(None, tid)
        consider(tid, None)
        for other in drivable:
            if other != tid:
                consider(tid, other)
    return arcs


class _Lp:
    """Columns and sparse rows, collected in plain lists and handed to HiGHS in bulk."""

    def __init__(self):
        self.cost, self.upper, self.integer = [], [], []
        self.row_lower, self.row_upper = [], []
        self.starts, self.index, self.value = [], [], []

    def col(self, cost, upper, integer):
        self.cost.append(cost)
        self.upper.append(upper)
        self.integer.append(integer)
        return len(self.cost) - 1

    def row(self, lower, upper, terms):
        """Add lower <= sum(coefficient * column) <= upper; terms maps column to coefficient."""
        self.row_lower.append(lower)
        self.row_upper.append(upper)
        self.starts.append(len(self.index))
        for col, coefficient in terms.items():
            if coefficient:
                self.index.append(col)
                self.value.append(coefficient)

    def load(self, highs):
        inf = highspy.kHighsInf
        ncol, nrow = len(self.cost), len(self.row_lower)
        cols = np.arange(ncol, dtype=np.int32)
        kinds = np.array(
            [int(highspy.HighsVarType.kInteger if i else highspy.HighsVarType.kContinuous) for i in self.integer],
            dtype=np.uint8,
        )
        lower = np.array([-inf if v is None else v for v in self.row_lower], dtype=np.float64)
        upper = np.array([inf if v is None else v for v in self.row_upper], dtype=np.float64)
        steps = [
            highs.addVars(ncol, np.zeros(ncol), np.array(self.upper, dtype=np.float64)),
            highs.changeColsCost(ncol, cols, np.array(self.cost, dtype=np.float64)),
            highs.changeColsIntegrality(ncol, cols, kinds),
            highs.addRows(
                nrow, lower, upper, len(self.index),
                np.array(self.starts, dtype=np.int32), np.array(self.index, dtype=np.int32),
                np.array(self.value, dtype=np.float64),
            ),
        ]
        if any(step != highspy.HighsStatus.kOk for step in steps):
            raise RuntimeError("HiGHS rejected the P01 model")


def solve(data_dir=DATA_DIR, time_limit=120.0, log=False):
    """Solve the instance in data_dir and return a JSON-serialisable solution dict.

    The dict has status, objective, assign, cancel and charge (see README.md), and
    solve_seconds. `log` prints the HiGHS log.
    """
    data = _load(data_dir)
    trips, vehicles, depots = data["trips"], data["vehicles"], data["depots"]
    lp = _Lp()

    # --- columns -------------------------------------------------------------------------
    cancel = {tid: lp.col(trip["penalty"], 1.0, True) for tid, trip in trips.items()}
    arcs = {vid: _arcs(vehicle, data) for vid, vehicle in vehicles.items()}
    for vid in vehicles:
        for arc in arcs[vid]:
            arc.col = lp.col(data["deadhead_cost_per_minute"] * arc.minutes, 1.0, True)

    # Where a truck may charge: the arcs whose wait at a depot contains the whole slot.
    waiting = {vid: defaultdict(list) for vid in vehicles}  # (slot, depot) -> arc columns
    for vid in vehicles:
        for arc in arcs[vid]:
            for slot in arc.slots:
                waiting[vid][slot, arc.depot].append(arc.col)

    use = {}  # (vid, slot, depot, kind) -> binary column: the truck is on that charger
    kwh = {}  # (vid, slot, depot, kind) -> continuous column: the energy it receives
    limit = {}  # the same key -> the most one slot can deliver
    for vid, vehicle in vehicles.items():
        for slot, depot in sorted(waiting[vid]):
            for kind in CHARGERS:
                if depots[depot]["count"][kind] < 1:
                    continue
                key = (vid, slot, depot, kind)
                limit[key] = min(vehicle["max_charge_kw"], depots[depot]["kw"][kind]) * SLOT / 60
                use[key] = lp.col(0.0, 1.0, True)
                kwh[key] = lp.col(data["slot_price"][slot] + data["degradation_cost_per_kwh"], limit[key], False)

    # --- coverage: one truck drives the leg, or it is cancelled ---------------------------
    for tid in trips:
        terms = {cancel[tid]: 1.0}
        for vid in vehicles:
            for arc in arcs[vid]:
                if arc.head == tid:
                    terms[arc.col] = 1.0
        lp.row(1.0, 1.0, terms)

    # --- sequence: each truck's arcs form one path from the start of its day to its end ----
    for vid in vehicles:
        lp.row(1.0, 1.0, {arc.col: 1.0 for arc in arcs[vid] if arc.tail is None})
        for tid in trips:
            terms = defaultdict(float)
            for arc in arcs[vid]:
                if arc.head == tid:
                    terms[arc.col] += 1.0
                if arc.tail == tid:
                    terms[arc.col] -= 1.0
            if terms:
                lp.row(0.0, 0.0, terms)

    # --- charging-window: charge only in a slot the truck waits through, on one charger ----
    for vid in vehicles:
        for (slot, depot), columns in waiting[vid].items():
            terms = {use[vid, slot, depot, kind]: 1.0 for kind in CHARGERS if (vid, slot, depot, kind) in use}
            if terms:
                terms.update({col: -1.0 for col in columns})
                lp.row(None, 0.0, terms)

    # --- charging-power: no energy without a charger, and no more than it can deliver ------
    for key, col in kwh.items():
        lp.row(None, 0.0, {col: 1.0, use[key]: -limit[key]})

    # --- charger-capacity: per depot, slot and charger type --------------------------------
    sharing = defaultdict(list)
    for (vid, slot, depot, kind), col in use.items():
        sharing[slot, depot, kind].append(col)
    for (slot, depot, kind), columns in sharing.items():
        if len(columns) > depots[depot]["count"][kind]:
            lp.row(None, float(depots[depot]["count"][kind]), {col: 1.0 for col in columns})

    # --- soc ----------------------------------------------------------------------------
    # room[v, t] is the SoC above min_soc_kwh at checkpoint t: the end of a leg, the end of
    # a slot the truck could charge in, or 24:00. Its bounds keep the SoC in range. From one
    # checkpoint to the next it gains the charges and loses the drives that ended in between.
    for vid, vehicle in vehicles.items():
        charges = [(slot, col) for (v, slot, _, _), col in kwh.items() if v == vid]
        times = sorted(
            {DAY}
            | {trips[arc.head]["end"] for arc in arcs[vid] if arc.head is not None}
            | {(slot + 1) * SLOT for slot, _ in charges}
        )
        span = vehicle["max_soc"] - vehicle["min_soc"]
        room = {when: lp.col(0.0, span, False) for when in times}
        change = {when: defaultdict(float) for when in times}

        def checkpoint(when, times=times):
            """The first checkpoint at or after `when`."""
            return next(t for t in times if t >= when)

        for slot, col in charges:
            change[(slot + 1) * SLOT][col] += 1.0
        for arc in arcs[vid]:
            change[checkpoint(arc.arrival)][arc.col] -= arc.kwh
            if arc.head is not None:
                change[trips[arc.head]["end"]][arc.col] -= trips[arc.head]["energy"]
        before = None
        for when in times:
            terms = {col: -coefficient for col, coefficient in change[when].items()}
            terms[room[when]] = 1.0
            start = 0.0
            if before is None:
                start = vehicle["initial_soc"] - vehicle["min_soc"]
            else:
                terms[room[before]] = -1.0
            lp.row(start, start, terms)
            before = when
        # After the deadhead that follows a leg: nothing else happens between the two.
        for tid in {arc.head for arc in arcs[vid] if arc.head is not None}:
            end = trips[tid]["end"]
            terms = {arc.col: -arc.kwh for arc in arcs[vid] if arc.tail == tid and arc.arrival > end}
            terms[room[end]] = 1.0
            lp.row(0.0, None, terms)
        # Back home at 24:00 with at least the initial SoC.
        lp.row(vehicle["initial_soc"] - vehicle["min_soc"], None, {room[DAY]: 1.0})

    # --- solve --------------------------------------------------------------------------
    highs = highspy.Highs()
    highs.setOptionValue("output_flag", bool(log))
    highs.setOptionValue("time_limit", float(time_limit))
    # Prove the optimum itself: the default 1e-4 gap is looser than the checker's tolerance.
    highs.setOptionValue("mip_rel_gap", 0.0)
    # The 0/1 values are written unrounded, so keep them well inside the checker's 1e-6.
    highs.setOptionValue("mip_feasibility_tolerance", 1e-9)
    lp.load(highs)
    highs.run()

    info = highs.getInfo()
    has_solution = info.primal_solution_status == int(highspy.SolutionStatus.kSolutionStatusFeasible)
    status = contract_status(highs.getModelStatus(), has_solution)
    seconds = float(highs.getRunTime())
    if not has_solution:
        return {"status": status, "objective": None, "assign": {}, "cancel": {}, "charge": {}, "solve_seconds": seconds}

    value = list(highs.getSolution().col_value)
    assign = {vid: {} for vid in vehicles}
    for vid in vehicles:
        covered = defaultdict(float)
        for arc in arcs[vid]:
            if arc.head is not None:
                covered[arc.head] += value[arc.col]
        assign[vid] = {tid: covered[tid] for tid in trips if covered[tid] != 0.0}
    charge = {vid: [] for vid in vehicles}
    for (vid, slot, _, kind), col in sorted(kwh.items()):
        if value[use[vid, slot, _, kind]] > 0.5 and value[col] > 1e-9:
            charge[vid].append({"slot": _hhmm(slot * SLOT), "charger": kind, "kwh": value[col]})
    return {
        "status": status,
        "objective": float(info.objective_function_value),
        "assign": assign,
        "cancel": {tid: value[col] for tid, col in cancel.items()},
        "charge": charge,
        "solve_seconds": seconds,
    }


if __name__ == "__main__":
    solution = solve()
    Path(__file__).with_name("solution.json").write_text(json.dumps(solution, indent=1), encoding="utf-8")
    print(f"status {solution['status']}, objective {solution['objective']}; wrote solution.json")
