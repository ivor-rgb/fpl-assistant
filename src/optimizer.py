"""
Optimisation layer, built on PuLP (open-source, bundles the CBC solver,
no license or API key needed).

Two separate solves:

1. best_starting_xi(): given a fixed 15-man squad, pick the highest
   expected-points valid starting XI, formation and captain for the
   upcoming gameweek. This is always exactly solvable, it's a small
   search space.

2. suggest_transfers(): given the current squad, bank, and free
   transfers, searches transfer combinations (0, 1 or 2 changes) for
   the one that maximises decay-weighted expected points over the
   horizon, after accounting for the -4 hit on any transfer beyond
   the free ones. This does NOT plan multiple future weeks of
   transfers simultaneously (that's a much bigger multi-period LP,
   the kind projects like sertalpbilal's FPL-Optimization-Tools do);
   it optimises this week's decision using multi-week expected value,
   which captures most of the benefit without the added complexity.

Chip value (Bench Boost, Triple Captain, Wildcard, Free Hit) is
evaluated using the same expected-points numbers, comparing "play it
now" against "hold it", rather than a separate arbitrary heuristic.
"""
import pulp

FORMATIONS = [
    # (GK, DEF, MID, FWD)
    (1, 3, 4, 3), (1, 3, 5, 2), (1, 4, 3, 3), (1, 4, 4, 2),
    (1, 4, 5, 1), (1, 5, 2, 3), (1, 5, 3, 2), (1, 5, 4, 1),
]
POSITION_LIMITS = {1: (2, 2), 2: (5, 5), 3: (5, 5), 4: (3, 3)}  # squad-wide, exactly these counts
MAX_PER_CLUB = 3
SQUAD_SIZE = 15
BUDGET_UNITS = 1000  # £100.0m, in FPL's tenths-of-a-million units


def best_starting_xi(squad_player_ids, elements_by_id, gw_scores):
    """
    squad_player_ids: list of 15 player ids currently owned
    gw_scores: {player_id: expected points this specific gameweek}
    Returns dict with starting_xi, bench (ordered), captain, vice_captain,
    formation, and expected_points.
    """
    best = None
    for gk_n, def_n, mid_n, fwd_n in FORMATIONS:
        by_pos = {1: [], 2: [], 3: [], 4: []}
        for pid in squad_player_ids:
            pos = elements_by_id[pid]["element_type"]
            by_pos[pos].append(pid)

        needed = {1: gk_n, 2: def_n, 3: mid_n, 4: fwd_n}
        if any(len(by_pos[p]) < needed[p] for p in needed):
            continue  # squad can't fill this formation

        starters = []
        for pos, count in needed.items():
            ranked = sorted(by_pos[pos], key=lambda pid: gw_scores.get(pid, 0), reverse=True)
            starters.extend(ranked[:count])

        total = sum(gw_scores.get(pid, 0) for pid in starters)
        # Captain doubles their points; pick the highest scorer among starters.
        capt = max(starters, key=lambda pid: gw_scores.get(pid, 0))
        total_with_captain = total + gw_scores.get(capt, 0)

        if best is None or total_with_captain > best["expected_points"]:
            bench = [pid for pid in squad_player_ids if pid not in starters]
            bench.sort(key=lambda pid: gw_scores.get(pid, 0), reverse=True)
            remaining = [pid for pid in starters if pid != capt]
            vice = max(remaining, key=lambda pid: gw_scores.get(pid, 0)) if remaining else capt
            best = {
                "formation": f"{def_n}-{mid_n}-{fwd_n}",
                "starting_xi": starters,
                "bench": bench,
                "captain": capt,
                "vice_captain": vice,
                "expected_points": round(total_with_captain, 2),
            }

    return best


def _squad_cost(player_ids, elements_by_id):
    return sum(elements_by_id[pid]["now_cost"] for pid in player_ids)


def _squad_valid(player_ids, elements_by_id):
    counts_by_pos = {1: 0, 2: 0, 3: 0, 4: 0}
    counts_by_club = {}
    for pid in player_ids:
        e = elements_by_id[pid]
        counts_by_pos[e["element_type"]] += 1
        counts_by_club[e["team"]] = counts_by_club.get(e["team"], 0) + 1

    for pos, (lo, hi) in POSITION_LIMITS.items():
        if not (lo <= counts_by_pos[pos] <= hi):
            return False
    if any(count > MAX_PER_CLUB for count in counts_by_club.values()):
        return False
    return True


BENCH_WEIGHT = 0.1  # bench points rarely count, so they're worth ~10% of a starter's
XI_LIMITS = {1: (1, 1), 2: (3, 5), 3: (2, 5), 4: (1, 3)}  # per-position limits in a starting XI


def suggest_transfers(current_squad_ids, bank_units, free_transfers, elements_by_id,
                       per_gw, decay=0.85, max_transfers_considered=2, hit_cost=4):
    """
    per_gw: {player_id: {event_id: expected points}} over the horizon.

    Scores a squad the way FPL actually scores it: for every gameweek in
    the horizon, the solver also picks the best valid starting XI and a
    captain. Starters count in full, the captain counts double, and the
    bench only counts at BENCH_WEIGHT. Later gameweeks are discounted by
    `decay`. So a transfer only looks good if it improves players who
    would actually start, not bench fodder.

    Solved separately for exactly 0, 1, 2 (and 3) transfers and returned
    as distinct scenarios. Same return shape as before.
    """
    events = sorted({gw for pts in per_gw.values() for gw in pts})
    if not events:
        return []
    first = events[0]
    weight = {gw: decay ** (gw - first) for gw in events}

    def xp(pid, gw):
        return per_gw.get(pid, {}).get(gw, 0.0)

    def horizon_value(pid):
        return sum(xp(pid, gw) * weight[gw] for gw in events)

    current_set = set(current_squad_ids)
    total_budget = sum(elements_by_id[pid]["now_cost"] for pid in current_squad_ids) + bank_units

    candidates_by_pos = {1: [], 2: [], 3: [], 4: []}
    for pid, e in elements_by_id.items():
        if pid in current_set or e.get("status") in ("u", "n"):
            continue
        candidates_by_pos[e["element_type"]].append(pid)
    candidate_pool = set(current_squad_ids)
    for pos, ids in candidates_by_pos.items():
        ids.sort(key=horizon_value, reverse=True)
        candidate_pool.update(ids[:30])
    candidate_list = list(candidate_pool)
    pos_of = {pid: elements_by_id[pid]["element_type"] for pid in candidate_list}

    scenarios = []
    hold_value = None

    for transfers_used in range(0, max_transfers_considered + 1):
        prob = pulp.LpProblem(f"squad_{transfers_used}_transfers", pulp.LpMaximize)
        pick = {pid: pulp.LpVariable(f"pick_{pid}", cat="Binary") for pid in candidate_list}
        start = {(pid, gw): pulp.LpVariable(f"start_{pid}_{gw}", cat="Binary")
                 for pid in candidate_list for gw in events}
        capt = {(pid, gw): pulp.LpVariable(f"capt_{pid}_{gw}", cat="Binary")
                for pid in candidate_list for gw in events}

        prob += pulp.lpSum(
            weight[gw] * xp(pid, gw) * (
                BENCH_WEIGHT * pick[pid]
                + (1 - BENCH_WEIGHT) * start[pid, gw]
                + capt[pid, gw]
            )
            for pid in candidate_list for gw in events
        )

        prob += pulp.lpSum(pick.values()) == SQUAD_SIZE
        for pos, (count, _) in POSITION_LIMITS.items():
            prob += pulp.lpSum(pick[pid] for pid in candidate_list if pos_of[pid] == pos) == count

        for club in {elements_by_id[pid]["team"] for pid in candidate_list}:
            prob += pulp.lpSum(pick[pid] for pid in candidate_list
                               if elements_by_id[pid]["team"] == club) <= MAX_PER_CLUB

        prob += pulp.lpSum(elements_by_id[pid]["now_cost"] * pick[pid] for pid in candidate_list) <= total_budget
        prob += pulp.lpSum(pick[pid] for pid in current_squad_ids if pid in pick) == SQUAD_SIZE - transfers_used

        for gw in events:
            prob += pulp.lpSum(start[pid, gw] for pid in candidate_list) == 11
            prob += pulp.lpSum(capt[pid, gw] for pid in candidate_list) == 1
            for pos, (lo, hi) in XI_LIMITS.items():
                n = pulp.lpSum(start[pid, gw] for pid in candidate_list if pos_of[pid] == pos)
                prob += n >= lo
                prob += n <= hi
            for pid in candidate_list:
                prob += start[pid, gw] <= pick[pid]
                prob += capt[pid, gw] <= start[pid, gw]

        prob.solve(pulp.PULP_CBC_CMD(msg=0))
        if pulp.LpStatus[prob.status] != "Optimal":
            continue

        value = pulp.value(prob.objective)
        new_squad = [pid for pid in candidate_list if pick[pid].value() > 0.5]
        hit = max(0, transfers_used - free_transfers) * hit_cost
        net = value - hit
        if transfers_used == 0:
            hold_value = value
        baseline = hold_value if hold_value is not None else value

        scenarios.append({
            "transfers_out": [pid for pid in current_squad_ids if pid not in new_squad],
            "transfers_in": [pid for pid in new_squad if pid not in current_set],
            "hit_taken": hit,
            "transfers_used": transfers_used,
            "expected_points_gain": round(net - baseline, 2),
            "new_squad_xp": round(net, 2),
        })

    return scenarios


def evaluate_chips(current_squad_ids, elements_by_id, gw_scores, xp_totals,
                    bank_units, free_transfers, blank_gw_player_ids=None):
    """
    Compares "play this chip now" against "hold it", using the same
    expected-points numbers as everything else. Returns a list of
    {"chip": name, "worth_it": bool, "reasoning": str, "value": float}
    """
    results = []
    blank_gw_player_ids = blank_gw_player_ids or set()

    xi = best_starting_xi(current_squad_ids, elements_by_id, gw_scores)
    bench_xp = sum(gw_scores.get(pid, 0) for pid in xi["bench"])

    # Bench Boost: worth it if the bench alone would meaningfully add points.
    results.append({
        "chip": "Bench Boost",
        "worth_it": bench_xp >= 8,
        "value": round(bench_xp, 2),
        "reasoning": f"Your bench is projected {bench_xp:.1f} points this week.",
    })

    # Triple Captain: worth it if the best captain option has an unusually high ceiling.
    capt_xp = gw_scores.get(xi["captain"], 0)
    results.append({
        "chip": "Triple Captain",
        "worth_it": capt_xp >= 9,
        "value": round(capt_xp, 2),
        "reasoning": f"Your best captain option is projected {capt_xp:.1f} points this week.",
    })

    # Wildcard: worth it if an unconstrained rebuild beats your current
    # squad's horizon total by a wide margin.
    all_ids_by_pos = {1: [], 2: [], 3: [], 4: []}
    for pid, e in elements_by_id.items():
        all_ids_by_pos[e["element_type"]].append(pid)
    for pos in all_ids_by_pos:
        all_ids_by_pos[pos].sort(key=lambda pid: xp_totals.get(pid, 0), reverse=True)

    # Greedy affordable XV as a rough "what's achievable" ceiling, not a
    # full budget-optimal solve, just enough to gauge the gap.
    budget = BUDGET_UNITS + bank_units - sum(elements_by_id[pid]["now_cost"] for pid in current_squad_ids)
    total_budget = BUDGET_UNITS  # simplification: assume a fresh full-budget rebuild
    rebuild = []
    spent = 0
    club_counts = {}
    for pos, (lo, hi) in POSITION_LIMITS.items():
        picked = 0
        for pid in all_ids_by_pos[pos]:
            if picked >= hi:
                break
            e = elements_by_id[pid]
            if spent + e["now_cost"] > total_budget:
                continue
            if club_counts.get(e["team"], 0) >= MAX_PER_CLUB:
                continue
            rebuild.append(pid)
            spent += e["now_cost"]
            club_counts[e["team"]] = club_counts.get(e["team"], 0) + 1
            picked += 1

    rebuild_xp = sum(xp_totals.get(pid, 0) for pid in rebuild)
    current_xp_total = sum(xp_totals.get(pid, 0) for pid in current_squad_ids)
    wildcard_gap = rebuild_xp - current_xp_total
    results.append({
        "chip": "Wildcard",
        "worth_it": wildcard_gap >= 15,
        "value": round(wildcard_gap, 2),
        "reasoning": f"An unconstrained rebuild projects {wildcard_gap:.1f} points higher than your current squad over the horizon.",
    })

    # Free Hit: worth it if several of your players have no fixture this gameweek.
    affected = [pid for pid in current_squad_ids if pid in blank_gw_player_ids]
    results.append({
        "chip": "Free Hit",
        "worth_it": len(affected) >= 3,
        "value": len(affected),
        "reasoning": f"{len(affected)} of your players have no fixture this gameweek.",
    })

    return results


# ---------------------------------------------------------------------------
# Chip planner
# ---------------------------------------------------------------------------
CHIP_NAMES = {"wildcard": "Wildcard", "freehit": "Free Hit", "bboost": "Bench Boost", "3xc": "Triple Captain"}
FIRST_HALF_LAST_GW = 19


def available_chips(chip_history, next_event_id):
    """
    chip_history: the "chips" list from entry/{id}/history/, e.g.
    [{"name": "bboost", "event": 3}, ...]. FPL gives one set of chips for
    GW1-19 and a fresh set for GW20-38. Returns the display names of the
    chips still available in the current half.
    """
    first_half = next_event_id <= FIRST_HALF_LAST_GW
    used = {c["name"] for c in chip_history
            if (c["event"] <= FIRST_HALF_LAST_GW) == first_half}
    return [label for key, label in CHIP_NAMES.items() if key not in used]


def _best_free_hit_xi(elements_by_id, gw_scores, budget_units, pool_per_pos=40):
    """Best possible XI (plus captain) for ONE gameweek with an unlimited rebuild."""
    by_pos = {1: [], 2: [], 3: [], 4: []}
    for pid, e in elements_by_id.items():
        if e.get("status") in ("u", "n"):
            continue
        by_pos[e["element_type"]].append(pid)
    pool = []
    for ids in by_pos.values():
        ids.sort(key=lambda pid: gw_scores.get(pid, 0), reverse=True)
        # Keep the top scorers plus the cheapest few so the budget always solves.
        cheapest = sorted(ids, key=lambda pid: elements_by_id[pid]["now_cost"])[:6]
        pool.extend(set(ids[:pool_per_pos]) | set(cheapest))
    pos_of = {pid: elements_by_id[pid]["element_type"] for pid in pool}

    prob = pulp.LpProblem("free_hit", pulp.LpMaximize)
    pick = {pid: pulp.LpVariable(f"p_{pid}", cat="Binary") for pid in pool}
    start = {pid: pulp.LpVariable(f"s_{pid}", cat="Binary") for pid in pool}
    capt = {pid: pulp.LpVariable(f"c_{pid}", cat="Binary") for pid in pool}
    prob += pulp.lpSum(gw_scores.get(pid, 0) * (start[pid] + capt[pid]) for pid in pool)
    prob += pulp.lpSum(pick.values()) == SQUAD_SIZE
    for pos, (count, _) in POSITION_LIMITS.items():
        prob += pulp.lpSum(pick[pid] for pid in pool if pos_of[pid] == pos) == count
    for club in {elements_by_id[pid]["team"] for pid in pool}:
        prob += pulp.lpSum(pick[pid] for pid in pool if elements_by_id[pid]["team"] == club) <= MAX_PER_CLUB
    prob += pulp.lpSum(elements_by_id[pid]["now_cost"] * pick[pid] for pid in pool) <= budget_units
    prob += pulp.lpSum(start.values()) == 11
    prob += pulp.lpSum(capt.values()) == 1
    for pos, (lo, hi) in XI_LIMITS.items():
        n = pulp.lpSum(start[pid] for pid in pool if pos_of[pid] == pos)
        prob += n >= lo
        prob += n <= hi
    for pid in pool:
        prob += start[pid] <= pick[pid]
        prob += capt[pid] <= start[pid]
    prob.solve(pulp.PULP_CBC_CMD(msg=0))
    if pulp.LpStatus[prob.status] != "Optimal":
        return None
    return pulp.value(prob.objective)


def plan_chips(squad_ids, elements_by_id, per_gw, bank_units, chips_left, next_event_id):
    """
    For every remaining gameweek in this half of the season (within the
    projection horizon), works out:
      - Triple Captain value: the extra points from tripling your best
        captain instead of doubling (= that captain's expected points)
      - Free Hit value: best possible one-week XI minus your own XI
    Then suggests which week to play each chip, never both in one week.
    """
    last_gw = FIRST_HALF_LAST_GW if next_event_id <= FIRST_HALF_LAST_GW else 38
    events = sorted({gw for pts in per_gw.values() for gw in pts if next_event_id <= gw <= last_gw})
    budget = sum(elements_by_id[pid]["now_cost"] for pid in squad_ids) + bank_units
    want_tc = "Triple Captain" in chips_left
    want_fh = "Free Hit" in chips_left

    rows = []
    for gw in events:
        scores = {pid: pts.get(gw, 0.0) for pid, pts in per_gw.items()}
        xi = best_starting_xi(squad_ids, elements_by_id, scores)
        row = {"gw": gw, "captain": xi["captain"], "tc_gain": round(scores.get(xi["captain"], 0), 2)}
        if want_fh:
            fh = _best_free_hit_xi(elements_by_id, scores, budget)
            row["fh_gain"] = round(fh - xi["expected_points"], 2) if fh is not None else 0.0
        rows.append(row)

    plan = {"rows": rows, "last_gw": last_gw, "tc_gw": None, "fh_gw": None,
            "show_tc": want_tc, "show_fh": want_fh}
    if not rows:
        return plan
    if want_tc and want_fh and len(rows) > 1:
        best = max(((a, b) for a in rows for b in rows if a["gw"] != b["gw"]),
                   key=lambda ab: ab[0]["tc_gain"] + ab[1]["fh_gain"])
        plan["tc_gw"], plan["fh_gw"] = best[0]["gw"], best[1]["gw"]
    elif want_tc:
        plan["tc_gw"] = max(rows, key=lambda r: r["tc_gain"])["gw"]
    elif want_fh:
        plan["fh_gw"] = max(rows, key=lambda r: r["fh_gain"])["gw"]
    return plan
