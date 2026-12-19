"""Regression tests for USDA nutrient selection by identity and unit.

The bug these tests lock down: the old display-name dict kept the last row
with a given name, so duplicate FDC Energy rows (1008/208 kcal and
1062/268 kJ) made egg/apple/banana report kJ as kcal, and missing exact
names printed "?" even when alternate identities existed.
"""

import contextlib
import importlib.util
import io
import sys
import urllib.error
from pathlib import Path

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "optional-skills/health/fitness-nutrition/scripts/nutrition_search.py"
)
_spec = importlib.util.spec_from_file_location("fitness_nutrition_search", SCRIPT)
assert _spec is not None
nutrition_search = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = nutrition_search
_spec.loader.exec_module(nutrition_search)


def flat(nutrient_id, number, name, unit, value):
    """A flat FDC search row (the observed API shape)."""
    return {
        "nutrientId": nutrient_id,
        "nutrientNumber": number,
        "name": name,
        "unitName": unit,
        "value": value,
    }


def nested(nutrient_id, number, name, unit, amount, rank=100):
    """A nested FDC detail row (nutrient{id, number, name, unitName} + amount)."""
    return {
        "nutrient": {
            "id": nutrient_id,
            "number": number,
            "name": name,
            "unitName": unit,
            "rank": rank,
        },
        "amount": amount,
    }


def food(*nutrients, fdc_id=748967, description="Test food"):
    return {
        "fdcId": fdc_id,
        "description": description,
        "foodNutrients": list(nutrients),
    }


def test_energy_prefers_208_kcal_over_268_kj():
    """Egg-like data: 208=148 kcal, 268=617 kJ; kcal must win."""
    egg = food(
        flat(1008, "208", "Energy", "kcal", 148),
        flat(1062, "268", "Energy", "kJ", 617),
    )
    selection = nutrition_search.energy(egg)
    assert selection.status == "value"
    assert selection.value == 148
    assert selection.unit == "kcal"
    assert selection.nutrient.id == 1008
    assert selection.nutrient.number == "208"


def test_energy_atwater_general_fallback():
    """Coconut-flour-like data: only 957/2047 kcal is reported."""
    coconut = food(flat(2047, "957", "Energy (Atwater General Factors)", "kcal", 438))
    selection = nutrition_search.energy(coconut)
    assert selection.value == 438
    assert selection.unit == "kcal"
    assert selection.nutrient.id == 2047
    assert "Atwater General" in selection.method


def test_atwater_general_before_specific():
    """Fish-like data: 957=197, 958=203; 957 must win (not 958)."""
    fish = food(
        flat(2047, "957", "Energy (Atwater General Factors)", "kcal", 197),
        flat(2048, "958", "Energy (Atwater Specific Factors)", "kcal", 203),
    )
    selection = nutrition_search.energy(fish)
    assert selection.value == 197
    assert selection.nutrient.id == 2047


def test_atwater_specific_when_only():
    """Specific factors are acceptable when general is absent."""
    food_ = food(flat(2048, "958", "Energy (Atwater Specific Factors)", "kcal", 203))
    selection = nutrition_search.energy(food_)
    assert selection.value == 203
    assert "Atwater Specific" in selection.method


def test_sugar_prefers_2000_269_and_does_not_sum():
    """Total Sugars (2000/269) wins over Sugars, Total (1063/269.3)."""
    food_ = food(
        flat(2000, "269", "Total Sugars", "g", 3.0),
        flat(1063, "269.3", "Sugars, Total", "g", 4.0),
    )
    selection = nutrition_search.select_nutrient(food_, nutrition_search.SUGARS, "g")
    assert selection.value == 3.0
    assert selection.nutrient.id == 2000


def test_sugar_zero_is_not_missing():
    """A reported 0.0 g sugar is a zero, not a missing nutrient."""
    food_ = food(
        flat(2000, "269", "Total Sugars", "g", 0.0),
        flat(1063, "269.3", "Sugars, Total", "g", 5.0),
    )
    selection = nutrition_search.select_nutrient(food_, nutrition_search.SUGARS, "g")
    assert selection.status == "zero"
    assert selection.value == 0.0


def test_sugar_fallback_to_269_3():
    food_ = food(flat(1063, "269.3", "Sugars, Total", "g", 4.0))
    selection = nutrition_search.select_nutrient(food_, nutrition_search.SUGARS, "g")
    assert selection.value == 4.0
    assert "Sugars, Total" in selection.method


def test_sugar_legacy_name_requires_identity():
    """The old sugar name is not an identity; a bare name match must fail."""
    with_identity = food(flat(2000, "269", "Sugars, total including NLEA", "g", 2.0))
    assert (
        nutrition_search.select_nutrient(
            with_identity, nutrition_search.SUGARS, "g"
        ).value
        == 2.0
    )

    bare = food(flat(None, None, "Sugars, total including NLEA", "g", 2.0))
    selection = nutrition_search.select_nutrient(
        bare, nutrition_search.SUGARS, "g", nutrition_search.LEGACY_SUGAR_NAME
    )
    assert selection.status == "missing"


def test_fiber_aoac_fallback():
    food_ = food(flat(2033, "293", "Total dietary fiber (AOAC 2011.25)", "g", 9.5))
    selection = nutrition_search.select_nutrient(food_, nutrition_search.FIBER, "g")
    assert selection.value == 9.5
    assert selection.nutrient.id == 2033
    assert "AOAC" in selection.method


def test_carbs_summation_fallback():
    food_ = food(flat(1050, "205.2", "Carbohydrate, by summation", "g", 30.0))
    selection = nutrition_search.select_nutrient(
        food_, nutrition_search.CARBOHYDRATE, "g"
    )
    assert selection.value == 30.0
    assert selection.nutrient.id == 1050
    assert "summation" in selection.method


def test_fat_nlea_fallback():
    food_ = food(flat(1085, "298", "Total fat (NLEA)", "g", 12.0))
    selection = nutrition_search.select_nutrient(food_, nutrition_search.FAT, "g")
    assert selection.value == 12.0
    assert selection.nutrient.id == 1085
    assert "NLEA" in selection.method


def test_primary_beats_fallback_when_both_exist():
    food_ = food(
        flat(1004, "204", "Total lipid (fat)", "g", 10.0),
        flat(1085, "298", "Total fat (NLEA)", "g", 12.0),
        flat(1005, "205", "Carbohydrate, by difference", "g", 30.0),
        flat(1050, "205.2", "Carbohydrate, by summation", "g", 31.0),
        flat(1079, "291", "Fiber, total dietary", "g", 8.0),
        flat(2033, "293", "Total dietary fiber (AOAC 2011.25)", "g", 9.0),
    )
    assert (
        nutrition_search.select_nutrient(food_, nutrition_search.FAT, "g").value == 10.0
    )
    assert (
        nutrition_search.select_nutrient(
            food_, nutrition_search.CARBOHYDRATE, "g"
        ).value
        == 30.0
    )
    assert (
        nutrition_search.select_nutrient(food_, nutrition_search.FIBER, "g").value
        == 8.0
    )


def test_flat_and_nested_rows_agree():
    """Search rows (flat name/value) and detail rows (nested amount) resolve alike."""
    flat_food = food(
        flat(1008, "208", "Energy", "kcal", 148),
        flat(1003, "203", "Protein", "g", 12.6),
    )
    nested_food = food(
        nested(1008, "208", "Energy", "kcal", 148),
        nested(1003, "203", "Protein", "g", 12.6),
    )
    assert nutrition_search.energy(flat_food).value == 148
    assert nutrition_search.energy(nested_food).value == 148
    assert (
        nutrition_search.select_nutrient(flat_food, nutrition_search.PROTEIN, "g").value
        == 12.6
    )
    assert (
        nutrition_search.select_nutrient(
            nested_food, nutrition_search.PROTEIN, "g"
        ).value
        == 12.6
    )


def test_flat_schema_with_nutrient_name_accepted():
    """The API spec shape uses nutrientName, not name."""
    food_ = food(
        {
            "nutrientName": "Energy",
            "nutrientId": 1008,
            "nutrientNumber": "208",
            "unitName": "kcal",
            "value": 148,
        }
    )
    selection = nutrition_search.energy(food_)
    assert selection.value == 148
    assert selection.unit == "kcal"


def test_id_or_number_sufficient():
    by_number = food(flat(None, "208", "Energy", "kcal", 52))
    assert nutrition_search.energy(by_number).value == 52

    by_id = food(flat(1008, None, "Energy", "kcal", 148))
    assert nutrition_search.energy(by_id).value == 148


def test_no_name_or_substring_fallback():
    """A substring name must never choose a nutrient; identity does."""
    food_ = food(
        flat(9999, "12345", "Energy (Atwater General Factors)", "kcal", 999),
        flat(1008, "208", "Energy", "kcal", 148),
    )
    selection = nutrition_search.energy(food_)
    assert selection.value == 148
    assert selection.nutrient.id == 1008

    only_name = food(
        flat(9999, "12345", "Energy (Atwater General Factors)", "kcal", 999)
    )
    assert nutrition_search.energy(only_name).status == "missing"


def test_same_name_different_ids_same_unit_uses_identity():
    """Two Energy rows share a name and unit; only the id/number pair can choose."""
    # Same display name "Energy" and same unit "kcal", but different identities.
    # The wrong row is last, so a last-name-wins lookup would pick 438.
    food_ = food(
        flat(1008, "208", "Energy", "kcal", 148),
        flat(2047, "957", "Energy", "kcal", 438),
    )
    selection = nutrition_search.energy(food_)
    assert selection.value == 148
    assert selection.unit == "kcal"
    assert selection.nutrient.id == 1008
    assert selection.nutrient.number == "208"
    assert selection.method == ""


def test_unit_is_part_of_the_key():
    """The same 1008/208 identity in kJ must not satisfy a kcal request."""
    food_ = food(flat(1008, "208", "Energy", "kJ", 617))
    assert nutrition_search.energy(food_).status == "missing"


def test_kj_only_reports_kj_not_kcal():
    """Fail closed: kJ-only data is labeled kJ, never invented as kcal."""
    food_ = food(flat(1062, "268", "Energy", "kJ", 617))
    selection = nutrition_search.energy(food_)
    assert selection.value == 617
    assert selection.unit == "kJ"
    assert "no kcal identity" in selection.method

    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        nutrition_search.display(food_)
    output = buffer.getvalue()
    assert "617 kJ" in output
    assert "617 kcal" not in output


def test_zero_vs_missing_in_display(capsys):
    food_ = food(
        flat(1008, "208", "Energy", "kcal", 52),
        flat(1003, "203", "Protein", "g", 0.0),
    )
    nutrition_search.display(food_)
    output = capsys.readouterr().out
    assert "Protein  : 0.0 g" in output
    assert "not reported g" in output


def test_display_egg_uses_148_not_617(capsys):
    egg = food(
        flat(1008, "208", "Energy", "kcal", 148),
        flat(1062, "268", "Energy", "kJ", 617),
        flat(1003, "203", "Protein", "g", 12.6),
        flat(1004, "204", "Total lipid (fat)", "g", 9.5),
        flat(1005, "205", "Carbohydrate, by difference", "g", 0.7),
        flat(1079, "291", "Fiber, total dietary", "g", 0.0),
        flat(2000, "269", "Total Sugars", "g", 0.0),
    )
    nutrition_search.display(egg)
    output = capsys.readouterr().out
    assert "Calories : 148 kcal" in output
    assert "617" not in output
    assert "Protein  : 12.6 g" in output


def test_detail_includes_identity(monkeypatch, capsys):
    data = food(
        flat(1008, "208", "Energy", "kcal", 148),
        flat(1062, "268", "Energy", "kJ", 617),
    )
    monkeypatch.setattr(nutrition_search, "fetch_food", lambda fdc_id: data)
    nutrition_search.detail(748967)
    output = capsys.readouterr().out
    assert "Energy" in output
    assert "1008" in output and "208" in output
    assert "1062" in output and "268" in output


def test_main_distinguishes_request_failure_from_no_results(monkeypatch, capsys):
    monkeypatch.setattr(nutrition_search, "search", lambda query, max_results=3: None)
    monkeypatch.setattr(sys, "argv", ["nutrition_search.py", "definitely-not-a-food"])
    nutrition_search.main()
    output = capsys.readouterr().out
    assert "Request failed" in output
    assert "No results found." not in output

    monkeypatch.setattr(
        nutrition_search, "search", lambda query, max_results=3: {"foods": []}
    )
    capsys.readouterr()
    nutrition_search.main()
    output = capsys.readouterr().out
    assert "No results found." in output
    assert "Request failed" not in output


def test_main_reads_stdin_queries(monkeypatch, capsys):
    calls = []

    def fake_search(query, max_results=3):
        calls.append(query)
        if query == "eggs":
            return {
                "foods": [
                    food(
                        flat(1008, "208", "Energy", "kcal", 148),
                        flat(1062, "268", "Energy", "kJ", 617),
                    )
                ]
            }
        return {"foods": []}

    monkeypatch.setattr(nutrition_search, "search", fake_search)
    monkeypatch.setattr(sys, "argv", ["nutrition_search.py", "-"])
    monkeypatch.setattr(sys, "stdin", io.StringIO("eggs\nmissing\n"))
    nutrition_search.main()
    output = capsys.readouterr().out
    assert calls == ["eggs", "missing"]
    assert "Calories : 148 kcal" in output
    assert "No results found." in output


def test_request_reports_429(monkeypatch, capsys):
    error = urllib.error.HTTPError(
        "https://api.nal.usda.gov/fdc/v1/foods/search",
        429,
        "Too Many Requests",
        None,
        None,
    )

    def boom(*args, **kwargs):
        raise error

    monkeypatch.setattr(nutrition_search.urllib.request, "urlopen", boom)
    assert nutrition_search._request("https://example.test") is None
    assert "HTTP 429" in capsys.readouterr().err
