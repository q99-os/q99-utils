"""A survey read for one well or many: the current definitive pass of each phase, and the drilled pass stitched
from the measured runs where the ACTUAL one was never compiled. Offsets are in feet, as EDM stores them."""

from q99_utils.integrations.mappers import SurveyPhase, openwells_edm
from q99_utils.integrations.mappers.openwells_edm import OpenWellsEDMMapper


class ScriptedDriver:
    """Answers each query with the next scripted result and keeps what it was asked."""

    def __init__(self, *results):
        self.results = list(results)
        self.calls = []

    async def query(self, sql, params=()):
        self.calls.append((sql, params))
        return self.results.pop(0)


def _station(well_id, md, north, east, phase="ACTUAL"):
    return {"well_id": well_id, "phase": phase, "def_survey_header_id": "H", "sequence_no": int(md),
            "md": md, "tvd": md, "inclination": 0.0, "azimuth": 0.0, "dogleg_severity": 0.0,
            "offset_north": north, "offset_east": east}


def _run_station(well_id, md, north):
    return {"well_id": well_id, "survey_header_id": "R", "header_date": None, "md": md, "tvd": md,
            "inclination": 30.0, "azimuth": 10.0, "dogleg_severity": 1.0, "offset_north": north, "offset_east": 0.0}


async def test_the_drilled_pass_comes_from_the_compiled_survey_else_from_the_measured_runs():
    driver = ScriptedDriver(
        [_station("A", 0.0, 0.0, 0.0), _station("A", 1000.0, 300.0, 0.0)],
        [_run_station("B", 500.0, 100.0), _run_station("B", 1500.0, 400.0)],
    )

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A", "B", "C"], phase=SurveyPhase.actual)

    assert [s["md"] for s in surveys["A"]] == [0.0, 1000.0]
    assert [s["md"] for s in surveys["B"]] == [500.0, 1500.0]
    assert {s["phase"] for s in surveys["B"]} == {"ACTUAL"}
    assert "C" not in surveys
    definitive, runs = driver.calls
    assert "h.phase = ?" in definitive[0] and definitive[1] == ("A", "B", "C", "ACTUAL")
    assert "survey_tool_id IS NOT NULL" in runs[0] and runs[1] == ("B", "C")


async def test_every_phase_comes_with_the_drilled_pass_stitched_where_none_was_compiled():
    driver = ScriptedDriver(
        [_station("A", 0.0, 0.0, 0.0, phase="PLAN"), _station("A", 900.0, 250.0, 0.0, phase="PLAN")],
        [_run_station("A", 500.0, 100.0), _run_station("A", 1500.0, 400.0)],
    )

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A"])

    assert [(s["phase"], s["md"]) for s in surveys["A"]] == [("PLAN", 0.0), ("PLAN", 900.0), ("ACTUAL", 500.0), ("ACTUAL", 1500.0)]
    assert "h.phase = ?" not in driver.calls[0][0] and driver.calls[0][1] == ("A",)


async def test_a_plan_asked_for_alone_never_reads_the_runs():
    driver = ScriptedDriver([_station("A", 0.0, 0.0, 0.0, phase="PLAN")])

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A"], phase=SurveyPhase.plan)

    assert [s["phase"] for s in surveys["A"]] == ["PLAN"]
    assert len(driver.calls) == 1


async def test_many_wells_are_read_a_chunk_at_a_time(monkeypatch):
    monkeypatch.setattr(openwells_edm, "_WELLS_PER_QUERY", 2)
    driver = ScriptedDriver(
        [_station("A", 0.0, 0.0, 0.0), _station("B", 0.0, 0.0, 0.0)],
        [_station("C", 0.0, 0.0, 0.0)],
    )

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A", "B", "C"], phase=SurveyPhase.actual)

    assert sorted(surveys) == ["A", "B", "C"]
    assert [params for _, params in driver.calls] == [("A", "B", "ACTUAL"), ("C", "ACTUAL")]


async def test_reading_leaves_the_rows_it_was_given_as_they_were():
    rows = [_station("A", 0.0, 0.0, 0.0)]
    driver = ScriptedDriver(rows)

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A"])

    assert rows[0]["well_id"] == "A" and "well_id" not in surveys["A"][0]


async def test_a_well_asked_for_twice_is_read_once():
    driver = ScriptedDriver([_station("A", 0.0, 0.0, 0.0)])

    surveys = await OpenWellsEDMMapper(driver=driver).fetch_surveys(["A", "A"])

    assert len(surveys["A"]) == 1 and driver.calls[0][1] == ("A",)
