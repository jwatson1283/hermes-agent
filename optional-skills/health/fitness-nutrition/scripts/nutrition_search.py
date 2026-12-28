#!/usr/bin/env python3
"""
nutrition_search.py — Search USDA FoodData Central for nutrition info.

Usage:
  python3 nutrition_search.py "chicken breast"
  python3 nutrition_search.py "rice" "eggs" "broccoli"
  python3 nutrition_search.py --detail 748967
  echo -e "oats\\nbanana\\nwhey protein" | python3 nutrition_search.py -

Reads USDA_API_KEY from the environment, falling back to DEMO_KEY.
No external dependencies.

Selection rule: nutrients are matched by FDC id/number and unit, never by
display name. Energy prefers 1008/208 kcal, then 2048/958 Atwater Specific,
then 2047/957 Atwater General; fat prefers 1004/204 g, then 1085/298 NLEA;
carbohydrate prefers 1005/205 g, then 1050/205.2 summation; fiber prefers
1079/291 g, then 2033/293 AOAC; sugar prefers 2000/269 g, then 1063/269.3 g.
A null value means "not reported", not "wrong identity": a missing primary
falls through to the next candidate instead of suppressing it. Missing and
zero are different results: missing prints "not reported", zero prints "0.0".
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Iterable, Optional

API_KEY = os.environ.get("USDA_API_KEY", "DEMO_KEY")
BASE = "https://api.nal.usda.gov/fdc/v1"


@dataclass(frozen=True)
class Nutrient:
    """One FDC nutrient row, normalized from either response shape."""

    id: Optional[int]
    number: Optional[str]
    name: Optional[str]
    unit: Optional[str]
    value: Optional[float]
    rank: Optional[int] = None


@dataclass(frozen=True)
class Selection:
    """The result of resolving one nutrient, including missing vs zero."""

    value: Optional[float]
    status: str  # "value", "zero", or "missing"
    unit: Optional[str]
    method: str  # display suffix, e.g. " (Atwater General)"
    nutrient: Optional[Nutrient] = None


# (nutrient id, nutrient number, display method) in precedence order.
# The id/number pair is the FDC identity; the unit prevents kcal/kJ confusion.
ENERGY_KCAL = (
    (1008, "208", ""),
    (2048, "958", " (Atwater Specific)"),
    (2047, "957", " (Atwater General)"),
)
ENERGY_KJ = ((1062, "268", ""),)
PROTEIN = ((1003, "203", ""),)
FAT = ((1004, "204", ""), (1085, "298", " (NLEA)"))
CARBOHYDRATE = ((1005, "205", ""), (1050, "205.2", " (summation)"))
FIBER = ((1079, "291", ""), (2033, "293", " (AOAC 2011.25)"))
SUGARS = ((2000, "269", ""), (1063, "269.3", " (Sugars, Total)"))

LEGACY_SUGAR_NAME = "Sugars, total including NLEA"


def _as_id(value) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return None
        return int(number) if number.is_integer() else None


def _as_number(value) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    # USDA sometimes sends "208.0" for the whole-number identities.
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    return text or None


def _as_float(value) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def normalize_nutrient(entry) -> Nutrient:
    """Extract id/number/name/unit/value from a flat or nested FDC row.

    Search responses use flat rows (name, nutrientId, nutrientNumber,
    unitName, value). Detail responses use nested rows (nutrient{id, number,
    name, unitName} plus amount). Both are accepted so the same resolver
    works for search and detail.
    """
    if not isinstance(entry, dict):
        return Nutrient(None, None, None, None, None)

    nested = entry.get("nutrient")
    if isinstance(nested, dict):
        return Nutrient(
            _as_id(nested.get("id")),
            _as_number(nested.get("number")),
            nested.get("name"),
            nested.get("unitName"),
            _as_float(entry.get("amount")),
            _as_int(nested.get("rank")),
        )

    nutrient_id = entry.get("nutrientId")
    if nutrient_id is None:
        nutrient_id = entry.get("id")
    number = entry.get("nutrientNumber")
    if number is None:
        number = entry.get("number")
    value = entry.get("value")
    if value is None:
        value = entry.get("amount")
    return Nutrient(
        _as_id(nutrient_id),
        _as_number(number),
        entry.get("nutrientName") or entry.get("name"),
        entry.get("unitName"),
        _as_float(value),
        _as_int(entry.get("rank")),
    )


def _same_unit(left: Optional[str], right: Optional[str]) -> bool:
    if not left or not right:
        return False
    return str(left).strip().casefold() == str(right).strip().casefold()


def _name_key(name: Optional[str]) -> str:
    return " ".join((name or "").split()).casefold()


def _make_selection(matches: Iterable[Nutrient], method: str) -> Selection:
    raw = list(matches)
    # A null value means "not reported", not "wrong identity": drop null rows
    # so a direct call cannot pin the lookup to "not reported" either.
    rows = [n for n in raw if n.value is not None]
    if not rows:
        first = raw[0] if raw else None
        return Selection(None, "missing", first.unit if first else None, method, first)
    if len(rows) > 1:
        # Same identity+unit should be one nutrient; keep deterministic order
        # and make a conflicting-value choice visible instead of silent.
        rows.sort(key=lambda n: (n.id is None, n.id or 0, n.number or ""))
        if len({n.value for n in rows}) > 1:
            print(
                "  note: conflicting rows for the same nutrient identity; "
                "using the first",
                file=sys.stderr,
            )
    nutrient = rows[0]
    status = "zero" if nutrient.value == 0 else "value"
    return Selection(nutrient.value, status, nutrient.unit, method, nutrient)


def _select_entries(
    entries: Iterable[Nutrient],
    candidates: Iterable[tuple],
    unit: str,
    legacy_name: Optional[str] = None,
) -> Selection:
    """Resolve candidates in precedence order, matching id/number and unit.

    Each candidate is (id, number, method). Matching prefers id+number, then
    id, then number, all with the requested unit. A legacy display name is a
    last resort only for a single row that carries a known sugar identity.
    Null rows are dropped before matching (null means "not reported", not
    "wrong identity"), so a null primary falls through to the next candidate;
    a total miss still reports the first null row's unit.
    """
    entries = list(entries)
    # A null value means "not reported", not "wrong identity". Filter null rows
    # before matching so a null primary falls through to the next candidate
    # instead of pinning the lookup to "not reported".
    usable = [n for n in entries if n.value is not None]
    # Remember the first null row so a total miss still reports its unit.
    null_row = next((n for n in entries if n.value is None), None)
    for nutrient_id, number, method in candidates:
        exact = [
            n
            for n in usable
            if n.id == nutrient_id and n.number == number and _same_unit(n.unit, unit)
        ]
        if exact:
            return _make_selection(exact, method)
        by_id = [n for n in usable if n.id == nutrient_id and _same_unit(n.unit, unit)]
        if by_id:
            return _make_selection(by_id, method)
        by_number = [
            n for n in usable if n.number == number and _same_unit(n.unit, unit)
        ]
        if by_number:
            return _make_selection(by_number, method)

    if legacy_name:
        matches = [
            n
            for n in usable
            if _name_key(n.name) == _name_key(legacy_name) and _same_unit(n.unit, unit)
        ]
        if len(matches) == 1:
            nutrient = matches[0]
            # The old sugar name is not an identity. Require id 2000 or
            # number 269, and reject a contradictory partner field.
            identity_ok = nutrient.id == 2000 or nutrient.number == "269"
            contradictory = nutrient.id not in (None, 2000) or nutrient.number not in (
                None,
                "269",
            )
            if identity_ok and not contradictory:
                return _make_selection(matches, " (legacy name)")

    if null_row is not None:
        return Selection(None, "missing", null_row.unit, "", null_row)
    return Selection(None, "missing", None, "", None)


def select_nutrient(food, candidates, unit, legacy_name=None) -> Selection:
    """Resolve one nutrient from a food dict (search or detail response)."""
    entries = [normalize_nutrient(n) for n in food.get("foodNutrients", [])]
    return _select_entries(entries, candidates, unit, legacy_name)


def _energy_from_entries(entries: Iterable[Nutrient]) -> Selection:
    """Return the best kcal value, or kJ when no kcal identity is reported."""
    for nutrient_id, number, method in ENERGY_KCAL:
        selection = _select_entries(entries, ((nutrient_id, number, method),), "kcal")
        if selection.status != "missing":
            return selection
    selection = _select_entries(entries, ENERGY_KJ, "kJ")
    if selection.status != "missing":
        return Selection(
            selection.value,
            selection.status,
            "kJ",
            " (kJ only; no kcal identity)",
            selection.nutrient,
        )
    return Selection(None, "missing", None, "", None)


def energy(food) -> Selection:
    """Return the best kcal value, or kJ when no kcal identity is reported."""
    return _energy_from_entries(_entries(food))


def _entries(food) -> list:
    return [normalize_nutrient(n) for n in food.get("foodNutrients", [])]


def format_amount(value: Optional[float]) -> str:
    if value is None:
        return "not reported"
    if value == 0:
        return "0.0"
    if float(value).is_integer():
        return str(int(value))
    return f"{value:g}"


def format_selection(selection: Selection) -> str:
    if selection.status == "missing":
        return "not reported"
    return format_amount(selection.value)


def _qty(selection: Selection, unit: str) -> str:
    if selection.status == "missing":
        return f"not reported {unit}"
    return f"{format_selection(selection)} {unit}{selection.method}"


def display(food) -> None:
    """Print per-100g macros using identity/unit selection."""
    entries = _entries(food)
    cal = _energy_from_entries(entries)
    prot = _select_entries(entries, PROTEIN, "g")
    fat = _select_entries(entries, FAT, "g")
    carb = _select_entries(entries, CARBOHYDRATE, "g")
    fiber = _select_entries(entries, FIBER, "g")
    sugar = _select_entries(entries, SUGARS, "g", LEGACY_SUGAR_NAME)

    print(f"  {food.get('description', 'N/A')}")
    print(f"    Calories : {_qty(cal, cal.unit or 'kcal')}")
    print(f"    Protein  : {_qty(prot, prot.unit or 'g')}")
    print(f"    Fat      : {_qty(fat, fat.unit or 'g')}")
    print(
        f"    Carbs    : {_qty(carb, carb.unit or 'g')} "
        f"(fiber: {_qty(fiber, fiber.unit or 'g')}, "
        f"sugar: {_qty(sugar, sugar.unit or 'g')})"
    )
    print(f"    FDC ID   : {food.get('fdcId', 'N/A')}")


def _request(url: str):
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as exc:
        if exc.code == 429:
            print(
                "  API error: HTTP 429 Too Many Requests (DEMO_KEY quota exhausted).",
                file=sys.stderr,
            )
        else:
            print(f"  API error: HTTP {exc.code} {exc.reason}", file=sys.stderr)
    except (urllib.error.URLError, json.JSONDecodeError, TimeoutError) as exc:
        print(f"  API error: {exc}", file=sys.stderr)
    return None


def search(query: str, max_results: int = 3):
    """Search FDC by name and return the raw response (or None on failure)."""
    encoded = urllib.parse.quote(query)
    url = (
        f"{BASE}/foods/search?api_key={API_KEY}"
        f"&query={encoded}&pageSize={max_results}"
        "&dataType=Foundation,SR%20Legacy"
    )
    return _request(url)


def fetch_food(fdc_id):
    """Fetch one food by FDC ID and return the raw response (or None)."""
    encoded = urllib.parse.quote(str(fdc_id))
    url = f"{BASE}/food/{encoded}?api_key={API_KEY}"
    return _request(url)


def detail(fdc_id) -> bool:
    """Print every nutrient row with its id/number/unit so identity is visible.

    Returns False when the fetch fails, so callers can exit non-zero: a 429 or
    an empty body must not look like success with an empty report.
    """
    data = fetch_food(fdc_id)
    if data is None:
        print("  No food data returned.", file=sys.stderr)
        return False
    entries = _entries(data)
    print(f"Food: {data.get('description', 'N/A')}")
    print(f"    {'Nutrient':<40} {'Amount':>12} {'Unit':<6} {'ID':>5} {'Number':>8}")
    print("    " + "-" * 78)
    for nutrient in sorted(
        entries, key=lambda n: (n.id is None, n.id or 0, n.number or "")
    ):
        print(
            f"    {nutrient.name or 'N/A':<40} "
            f"{format_amount(nutrient.value):>12} "
            f"{nutrient.unit or '':<6} "
            f"{(nutrient.id if nutrient.id is not None else '-'):>5} "
            f"{nutrient.number or '':>8}"
        )
    return True


def main() -> int:
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    if args[0] == "--detail":
        if len(args) < 2:
            print("usage: nutrition_search.py --detail FDC_ID", file=sys.stderr)
            return 2
        return 0 if detail(args[1]) else 1

    if args[0] == "-":
        queries = [line.strip() for line in sys.stdin if line.strip()]
    else:
        queries = args

    for index, query in enumerate(queries):
        if index:
            time.sleep(1)  # DEMO_KEY allows 30 requests/hour; stay polite.
        print(f"\n--- {query.upper()} (per 100g) ---")
        data = search(query, max_results=5)
        if data is None:
            print("  Request failed; no results returned.")
        elif not data.get("foods"):
            print("  No results found.")
        else:
            for food in data["foods"]:
                display(food)
                print()

    if API_KEY == "DEMO_KEY":
        print("\nTip: using DEMO_KEY (30 req/hr). Set USDA_API_KEY for higher limits.")
        print("Free signup: https://fdc.nal.usda.gov/api-key-signup/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
