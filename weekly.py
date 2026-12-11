"""Optimize seven days of existing cafeteria meal candidates."""
import json
from collections import defaultdict

import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_matrix

from cafeteria import (CARB_MIN, FAT_SHARE_MIN, MACROS, PROTEIN_MIN,
                       SODIUM_LIMIT, TARGETS, WEIGHTS, eligible_meals)
from config import SLOT_LABELS

DAYS = ("월", "화", "수", "목", "금", "토", "일")
MAX_MENU_DAYS = 3


def meal_key(raw):
    return tuple(sorted(name.strip() for name in json.loads(raw) if name.strip()))


def plan_week(meals, profile, budget, *, value=False, allergies=(), excluded=(),
              protein_target=None, protein_floor=None, lean=False):
    """Return a weekly selection under one hard budget and daily nutrition constraints."""
    eligible = eligible_meals(meals, value=True, sources=None, excluded=excluded,
                              allergies=allergies).reset_index(drop=True)
    slots = eligible["slot"].to_numpy()
    slot_sets = {slot: np.flatnonzero(slots == slot) for slot in SLOT_LABELS}
    if not all(len(indices) for indices in slot_sets.values()):
        return None

    targets = np.array(TARGETS[profile])
    weights = WEIGHTS.copy()
    if protein_target is not None:
        targets[2] = protein_target
        weights[2] = 4
    weights /= weights.sum()
    intake = eligible[list(MACROS)].to_numpy(dtype=float).T
    sodium = eligible["sodium_mg"].to_numpy(dtype=float)
    prices = np.rint(eligible["base_cost_won"].to_numpy(dtype=float) * 100)
    count = len(eligible)
    horizon = len(DAYS)
    meal_variables = horizon * count
    rows, columns, coefficients, lower, upper = [], [], [], [], []
    integrality = [1] * meal_variables + [0] * (horizon * len(MACROS))
    groups = defaultdict(list)
    for index, raw in enumerate(eligible["menu_json"]):
        groups[meal_key(raw)].append(index)

    def constrain(indices, terms=1, *, low=-np.inf, high=np.inf):
        indices = np.asarray(indices, dtype=int)
        rows.extend([len(lower)] * len(indices))
        columns.extend(indices.tolist())
        coefficients.extend(np.broadcast_to(terms, indices.shape).tolist())
        lower.append(low)
        upper.append(high)

    def binary():
        index = len(integrality)
        integrality.append(1)
        return index

    for day in range(horizon):
        daily = np.arange(day * count, (day + 1) * count)
        for indices in slot_sets.values():
            constrain(daily[indices], low=1, high=1)
        constrain(daily, sodium, high=SODIUM_LIMIT)
        constrain(daily, intake[1], low=CARB_MIN)
        constrain(daily, intake[2], low=max(PROTEIN_MIN[profile], protein_floor or 0))
        constrain(daily, 9 * intake[3] - FAT_SHARE_MIN * intake[0], low=0)
        for index, nutrient in enumerate(intake):
            deficit = meal_variables + day * len(MACROS) + index
            constrain(np.r_[daily, deficit], np.r_[nutrient / targets[index], 1], low=1)

    menu_uses = []
    for indices in groups.values():
        by_day = [np.asarray(indices) + day * count for day in range(horizon)]
        if len({slots[i] for i in indices}) > 1:
            # A meal composition may occur in more than one slot on a day.
            # This indicator counts dates rather than servings.
            presence = []
            for candidates in by_day:
                used = binary()
                constrain(np.r_[candidates, used], np.r_[np.ones(len(candidates)), -len(SLOT_LABELS)], high=0)
                constrain(np.r_[candidates, used], np.r_[np.ones(len(candidates)), -1], low=0)
                presence.append(np.array([used]))
        else:
            # Within one slot, its daily sum already has the range {0, 1}.
            presence = by_day
        across_week = np.concatenate(presence)
        constrain(across_week, high=MAX_MENU_DAYS)
        for today, tomorrow in zip(presence, presence[1:]):
            constrain(np.r_[today, tomorrow], high=1)
        used_at_all = binary()
        constrain(np.r_[across_week, used_at_all],
                  np.r_[np.ones(len(across_week)), -MAX_MENU_DAYS], high=0)
        constrain(np.r_[across_week, used_at_all],
                  np.r_[np.ones(len(across_week)), -1], low=0)
        menu_uses.append(used_at_all)

    constrain(menu_uses, high=horizon * len(SLOT_LABELS))
    width = len(integrality)
    cost = np.zeros(width)
    cost[:meal_variables] = np.tile(prices, horizon)
    constrain(np.arange(meal_variables), cost[:meal_variables], high=budget * 100)
    loss = np.zeros(width)
    loss[meal_variables:meal_variables + horizon * len(MACROS)] = np.tile(weights, horizon) / horizon
    diversity = np.zeros(width)
    diversity[menu_uses] = -1
    fat = np.zeros(width)
    fat[:meal_variables] = np.tile(intake[3], horizon)
    criteria = [(diversity, 20), (cost if value else loss, 12)]
    if value:
        criteria.append((loss, 5))
    if lean:
        criteria.append((fat, 5))
    if not value:
        criteria.append((cost, 5))

    def optimize(objective, seconds):
        matrix = coo_matrix((coefficients, (rows, columns)),
                            shape=(len(lower), width)).tocsc()
        return milp(objective, integrality=integrality,
                    bounds=Bounds(np.zeros(width), np.ones(width)),
                    constraints=LinearConstraint(matrix, lower, upper),
                    options={"time_limit": seconds, "mip_rel_gap": 0.0})

    def build_feasible_week(order):
        """Use the daily solver to get feasible schedules early on the common catalog."""
        from cafeteria import plan_meals
        working = eligible
        daily_plans = []
        remaining = budget * 100
        for choice in dict.fromkeys(order):
            frequency = order.count(choice)
            ceiling = remaining // (frequency * 100)
            plan = plan_meals(working, profile, ceiling, value=True,
                              protein_target=protein_target, protein_floor=protein_floor)
            if plan is None:
                return None
            daily_plans.append(plan["meals"])
            picked_keys = {meal_key(raw) for raw in plan["meals"]["menu_json"]}
            working = working.loc[~working["menu_json"].map(lambda raw: meal_key(raw) in picked_keys)]
            remaining -= frequency * plan["price_cents"]
        selections = []
        for day, choice in enumerate(order):
            selections.extend(day * count + int(idx) for idx in daily_plans[choice].index)
        return np.asarray(selections, dtype=int)

    def distinct_count(indexes):
        return len({meal_key(raw) for raw in eligible.iloc[indexes % count]["menu_json"]})

    try:
        chosen = build_feasible_week(tuple(range(horizon)))
    except RuntimeError:
        chosen = None
    if chosen is not None and distinct_count(chosen) == horizon * len(SLOT_LABELS):
        # There are only 21 servings, so a feasible plan with 21 distinct
        # compositions already proves the diversity objective is optimal.
        constrain(menu_uses, low=horizon * len(SLOT_LABELS))
        criteria = criteria[1:]

    proven = True
    for objective, seconds in criteria:
        result = optimize(objective, seconds)
        if result.status == 2 and chosen is None:
            return None
        if result.status in (0, 1) and result.x is not None:
            candidate = np.flatnonzero(result.x[:meal_variables] > .5)
            if chosen is None or objective is not diversity or distinct_count(candidate) >= distinct_count(chosen):
                chosen = candidate
        if result.status != 0:
            proven = False
            if chosen is None and result.status == 1:
                chosen = build_feasible_week((0, 1, 0, 1, 2, 0, 2))
            if chosen is None or result.status not in (0, 1):
                raise RuntimeError("제한 시간 안에 주간 식단을 확인하지 못했어. 예산이나 제외 조건을 조정해 다시 시도해 줘.")
            break
        active = np.flatnonzero(objective)
        constrain(active, objective[active], high=float(result.fun) + 1e-7)

    selected = eligible.iloc[chosen % count].copy()
    selected["day"] = chosen // count
    selected["_slot_order"] = selected["slot"].map(dict(zip(SLOT_LABELS, range(len(SLOT_LABELS)))))
    selected = selected.sort_values(["day", "_slot_order"]).drop(columns="_slot_order")
    price_cents = int(prices[chosen % count].sum())
    date_sets = defaultdict(set)
    for row in selected.itertuples():
        date_sets[meal_key(row.menu_json)].add(row.day)
    if (len(selected) != horizon * len(SLOT_LABELS)
        or (selected.groupby(["day", "slot"]).size() != 1).any()
        or price_cents > budget * 100
        or any(len(days) > MAX_MENU_DAYS or any(d + 1 in days for d in days) for days in date_sets.values())):
        raise RuntimeError("주간 추천 결과의 예산 또는 반복 조건을 확인하지 못했어.")
    totals = selected.groupby("day")[list(MACROS) + ["sodium_mg"]].sum()
    if ((totals["carb_g"] < CARB_MIN - 1e-6).any()
        or (totals["protein_g"] < max(PROTEIN_MIN[profile], protein_floor or 0) - 1e-6).any()
        or (totals["sodium_mg"] > SODIUM_LIMIT + 1e-6).any()
        or (9 * totals["fat_g"] < FAT_SHARE_MIN * totals["energy_kcal"] - 1e-6).any()):
        raise RuntimeError("주간 추천의 하루별 영양 조건을 확인하지 못했어.")
    return {"meals": selected, "price_cents": price_cents,
            "unique_menus": len(date_sets), "optimal": proven}

