from typing import Any

from q99_utils.integrations.mappers.openwells_base import OpenWellsAgentMapper, SurveyPhase

# A station deeper than this (20 km, in feet) is a typing error, not a well.
_MAX_STATION_MD_FT = 65_000

# SQL Server takes at most 2,100 parameters in one query.
_WELLS_PER_QUERY = 1_000

_CURRENT_SURVEYS = """
    WITH ranked AS (
        SELECT
            h.well_id,
            h.def_survey_header_id,
            h.phase,
            ROW_NUMBER() OVER (
                PARTITION BY h.well_id, h.phase
                ORDER BY
                    CASE WHEN EXISTS (
                        SELECT 1 FROM CD_DEFINITIVE_SURVEY_STATION o
                        WHERE o.def_survey_header_id = h.def_survey_header_id
                          AND o.offset_north IS NOT NULL
                    ) THEN 0 ELSE 1 END,
                    h.update_date DESC,
                    CASE WHEN (
                        SELECT MAX(d.md) FROM CD_DEFINITIVE_SURVEY_STATION d
                        WHERE d.def_survey_header_id = h.def_survey_header_id
                    ) IS NULL THEN 1 ELSE 0 END,
                    (
                        SELECT MAX(d.md) FROM CD_DEFINITIVE_SURVEY_STATION d
                        WHERE d.def_survey_header_id = h.def_survey_header_id
                    ) DESC,
                    h.def_survey_header_id
            ) AS rn
        FROM CD_DEFINITIVE_SURVEY_HEADER h
        WHERE
            {scope}
            AND EXISTS (
                SELECT 1 FROM CD_DEFINITIVE_SURVEY_STATION s
                WHERE s.def_survey_header_id = h.def_survey_header_id
            )
    )
    SELECT
        r.well_id,
        r.phase,
        dss.def_survey_header_id,
        dss.sequence_no,
        dss.md,
        dss.tvd,
        dss.inclination,
        dss.azimuth,
        dss.dogleg_severity,
        dss.offset_north,
        dss.offset_east
    FROM CD_DEFINITIVE_SURVEY_STATION dss
    INNER JOIN ranked r
        ON r.def_survey_header_id = dss.def_survey_header_id
        AND r.rn = 1
    ORDER BY r.well_id ASC, r.phase ASC, dss.sequence_no ASC
"""

# Measured runs only: a run with a survey tool. Plan imports and designs carry none.
_MEASURED_RUNS = """
    SELECT
        h.well_id,
        h.survey_header_id,
        h.header_date,
        s.md,
        s.tvd,
        s.inclination,
        s.azimuth,
        s.dogleg_severity,
        s.offset_north,
        s.offset_east
    FROM CD_SURVEY_HEADER h
    INNER JOIN CD_SURVEY_STATION s ON s.survey_header_id = h.survey_header_id
    WHERE {scope} AND h.survey_tool_id IS NOT NULL
"""


def stitch_measured_runs(stations: list[dict]) -> list[dict]:
    """The drilled pass of a well whose ACTUAL definitive survey was never compiled, rebuilt from
    its measured survey runs (``CD_SURVEY_STATION``, one ``survey_header_id`` per run).

    Runs apply in date order, each replacing only the stretch of MD it measured. A run without
    azimuth (a drift or inclination-only tool: every azimuth empty or zero) never replaces one
    that has it, and its stations are dropped below the deepest azimuth station, where its path
    no longer follows the hole. Impossible stations (deeper than 20 km, TVD past MD) drop.
    Returned in the shape of the definitive stations: phase ACTUAL, numbered along the path.
    """
    runs: dict[Any, list[dict]] = {}
    for st in stations:
        md, tvd = st.get("md"), st.get("tvd")
        if md is None or md > _MAX_STATION_MD_FT or (tvd is not None and tvd > md + 3):
            continue
        runs.setdefault(st["survey_header_id"], []).append(st)

    def ordered(run: list[dict]) -> tuple:
        dated = run[0].get("header_date")
        return (any(s.get("azimuth") for s in run), dated is not None, dated or 0, run[0]["md"])

    kept: list[tuple[dict, bool]] = []
    for run in sorted((sorted(r, key=lambda s: s["md"]) for r in runs.values()), key=ordered):
        lo, hi, azimuth = run[0]["md"], run[-1]["md"], any(s.get("azimuth") for s in run)
        kept = [k for k in kept if not lo <= k[0]["md"] <= hi] + [(s, azimuth) for s in run]
    deepest = max((s["md"] for s, azimuth in kept if azimuth), default=None)
    path = sorted((s for s, azimuth in kept if azimuth or deepest is None or s["md"] <= deepest), key=lambda s: s["md"])
    return [
        {
            "phase": SurveyPhase.actual.value,
            "def_survey_header_id": None,
            "sequence_no": n,
            "md": s["md"],
            "tvd": s.get("tvd"),
            "inclination": s.get("inclination"),
            "azimuth": s.get("azimuth"),
            "dogleg_severity": s.get("dogleg_severity"),
            "offset_north": s.get("offset_north"),
            "offset_east": s.get("offset_east"),
        }
        for n, s in enumerate(path)
    ]


class OpenWellsEDMMapper(OpenWellsAgentMapper):
    """OpenWells agent mapper for the EDM schema.

    Canonical SQL is written in MSSQL T-SQL. For non-tsql dialects the
    ``_compile`` seam transpiles at execute time, which needs the ``openwells``
    extra (``pip install q99-utils[openwells]``).
    """

    def __init__(
        self,
        driver: Any,
        *,
        dialect: str = "tsql",
    ):
        self._driver = driver
        self._dialect = dialect

    def _compile(self, sql: str) -> str:
        if self._dialect == "tsql":
            return sql
        import sqlglot
        return sqlglot.transpile(sql, read="tsql", write=self._dialect)[0]

    async def fetch_general(self, well_id: str) -> list[dict]:
        """The well's header row; ``name`` follows the same rule as :meth:`fetch_wells`."""
        sql = """
            SELECT
                well_id, well_legal_name, well_common_name,
                COALESCE(
                    NULLIF(LTRIM(RTRIM(well_common_name)), ''),
                    NULLIF(LTRIM(RTRIM(well_legal_name)), '')
                ) AS name,
                well_uwi, well_uwi_type, api_no, site_id, completion_well_id,
                field_name, field_number, well_operator, well_operator_original, target_formation,
                loc_country, loc_state, loc_county,
                geo_latitude, geo_longitude, geo_offset_east, geo_offset_north, datum_name,
                is_offshore, is_platform, is_subsea, is_multilateral, is_lake_drilled,
                lake_height, well_geometry, wellhead_depth, water_depth,
                spud_date, conductor_install_date, regulatory_spud_date, regulatory_install_date,
                redrill_no, redrill_prev_well_id, previous_well_name,
                is_h2s_present, is_co2_present, is_lsa_present,
                maasp_a, maasp_b, maasp_c, maasp_d,
                lease_type, well_net_int, well_working_int,
                lahee_class, well_purpose,
                remarks, reason, well_desc, well_desc_alternate, well_directions, road_description
            FROM CD_WELL_SOURCE
            WHERE well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_activities(self, well_id: str) -> list[dict]:
        sql = """
            SELECT
                activity_id,
                event_id,
                time_from,
                time_to,
                activity_duration,
                activity_phase,
                step_no,
                activity_class,
                activity_code,
                activity_subcode,
                npt_level,
                failure_id,
                daily_id,
                activity_memo,
                md_from,
                md_to,
                off_bottom_torque,
                on_bottom_torque,
                pickup_weight,
                slackoff_weight,
                service_company
            FROM DM_ACTIVITY
            WHERE
                well_id = ?
            ORDER BY time_from
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_activity_span(self, well_id: str) -> dict | None:
        """First and last activity timestamps. An aggregate rather than a read
        of the log: callers that only need the well's extent shouldn't pay for
        every row."""
        sql = """
            SELECT
                MIN(time_from) AS first_from,
                MAX(time_from) AS last_from,
                MAX(time_to) AS last_to
            FROM DM_ACTIVITY
            WHERE well_id = ? AND time_from IS NOT NULL
        """
        rows = await self._driver.query(sql=self._compile(sql), params=(well_id,))
        return rows[0] if rows else None

    async def fetch_activity_days(self) -> list[dict]:
        """One row per well per calendar day of logged activity, fleet-wide.

        ``day_advanced`` marks days the hole actually deepened — the same test
        the per-well criterion applies row by row, pushed into SQL because the
        alternative is reading the whole fleet's activity log to answer it.
        """
        sql = """
            SELECT
                well_id,
                CAST(time_from AS DATE) AS d,
                MAX(time_from) AS day_last_from,
                MAX(time_to) AS day_last_to,
                MAX(md_to) AS day_max_md,
                MAX(CASE WHEN md_to IS NOT NULL
                          AND (md_from IS NULL OR md_from <> md_to)
                         THEN 1 ELSE 0 END) AS day_advanced
            FROM DM_ACTIVITY
            WHERE time_from IS NOT NULL
            GROUP BY well_id, CAST(time_from AS DATE)
        """
        return await self._driver.query(sql=self._compile(sql), params=())

    async def fetch_events(self, well_id: str) -> list[dict]:
        """The well's events and their declared codes."""
        sql = "SELECT event_id, event_code FROM DM_EVENT WHERE well_id = ?"
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_surveys(self, well_ids: list[str], phase: SurveyPhase | None = None) -> dict[str, list[dict]]:
        """Each well's survey stations, keyed by well and tagged by the ``phase`` of their pass; only that
        phase's when one is given. Wells without any are left out. Two queries per thousand wells.

        One header per phase — each is a full path, so pooling them interleaves into a sawtooth. The current
        one wins (:data:`_CURRENT_SURVEYS`). Ordered by the survey's own ``sequence_no``, so a sidetrack keeps
        its running order.

        A well whose ACTUAL definitive was never compiled still has its measured runs: its drilled pass is
        stitched from them (:func:`stitch_measured_runs`). A plan never stands in for it.
        """
        well_ids = list(dict.fromkeys(well_ids))
        surveys: dict[str, list[dict]] = {}
        for start in range(0, len(well_ids), _WELLS_PER_QUERY):
            chunk = well_ids[start:start + _WELLS_PER_QUERY]
            scope = f"h.well_id IN ({', '.join(['?'] * len(chunk))})"
            params: tuple = tuple(chunk)
            if phase is not None:
                scope += " AND h.phase = ?"
                params += (phase.value,)
            drilled = set()
            for row in await self._driver.query(sql=self._compile(_CURRENT_SURVEYS.format(scope=scope)), params=params):
                surveys.setdefault(row["well_id"], []).append({key: value for key, value in row.items() if key != "well_id"})
                if row["phase"] == SurveyPhase.actual:
                    drilled.add(row["well_id"])
            uncompiled = [well_id for well_id in chunk if well_id not in drilled]
            if phase not in (None, SurveyPhase.actual) or not uncompiled:
                continue
            runs_sql = _MEASURED_RUNS.format(scope=f"h.well_id IN ({', '.join(['?'] * len(uncompiled))})")
            runs: dict[str, list[dict]] = {}
            for row in await self._driver.query(sql=self._compile(runs_sql), params=tuple(uncompiled)):
                runs.setdefault(row["well_id"], []).append(row)
            for well_id, stations in runs.items():
                stitched = stitch_measured_runs(stations)
                if stitched:
                    surveys.setdefault(well_id, []).extend(stitched)
        return surveys

    async def fetch_depth_offset(self, well_id: str) -> float:
        """How much to add to a logged depth before converting it. Coalesced to
        zero: an unset offset is no offset, not a missing depth."""
        rows = await self._driver.query(
            sql=self._compile(
                "SELECT COALESCE(water_depth, 0) AS depth_offset "
                "FROM CD_WELL_SOURCE WHERE well_id = ?"
            ),
            params=(well_id,),
        )
        return rows[0]["depth_offset"] if rows else 0.0

    async def fetch_datum(self, well_id: str) -> list[dict]:
        """Elevation of the well's depth references."""
        sql = """
            SELECT datum_elevation, datum_name, datum_type, is_default
            FROM CD_DATUM
            WHERE well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_formations(self, well_id: str) -> list[dict]:
        """Formation tops actually hit, shallowest first.

        ACTUAL only; PLAN/PROTOTYPE rows are prognoses. On ACTUAL rows the
        ``prognosed_*`` columns carry the picked depth. Sidetracks pick the same
        top twice, so ``wellbore_id`` travels with the row.
        """
        sql = """
            SELECT DISTINCT
                cwf.wellbore_id,
                cwf.formation_name,
                cwf.prognosed_md AS md_top,
                cwf.prognosed_base_md AS md_base,
                cwf.prognosed_tvd AS tvd_top,
                cwf.prognosed_base_tvd AS tvd_base,
                cwf.dip_angle,
                clc.lithology,
                cwf.comments
            FROM CD_WELLBORE_FORMATION cwf
            LEFT JOIN CD_LITHOLOGY_CLASS clc
                ON clc.lithology_id = cwf.lithology_id
            WHERE
                cwf.well_id = ?
                AND cwf.phase = 'ACTUAL'
                AND cwf.formation_name IS NOT NULL
            ORDER BY cwf.prognosed_md ASC
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_casing(self, well_id: str) -> list[dict]:
        sql = """
            SELECT DISTINCT
                dpr.date_report,
                dpd.nominal_size,
                dpr.run_length,
                ca.hole_size,
                dpr.event_id,
                dpr.assembly_id,
                ca.assembly_name
            FROM DM_PIPE_RUN AS dpr
            RIGHT JOIN DM_PIPE_DATA AS dpd
                ON dpr.assembly_id = dpd.assembly_id
            LEFT JOIN CD_ASSEMBLY AS ca
                ON ca.assembly_id = dpr.assembly_id
            WHERE dpr.well_id = ?
                AND dpd.comp_name = 'Casing'
                AND dpr.run_tally_type = 'RUN'
                AND ca.string_type = 'Casing'
            ORDER BY dpr.date_report
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_casing_runs(self, well_id: str) -> list[dict]:
        """How each casing string went in: in hole, on bottom and landed, hours circulated, the maximum hole
        angle (degrees), fluid lost while running (bbl) and the casing crew, as entered."""
        sql = """
            SELECT
                assembly_id,
                event_id,
                run_number,
                date_in_hole,
                date_on_bottom,
                date_landed,
                hours_circulated,
                max_hole_angle,
                fluid_lost_vol,
                contractor
            FROM DM_CASING
            WHERE well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_report_day_phases(self, well_id: str) -> list[dict]:
        """The phases booked on the daily report of each casing run's and cement job's own report date, in the same
        event: one row per record and phase, ``record`` being ``casing`` (``id`` its assembly) or ``cement`` (``id``
        its job). Neither report carries a phase of its own; this is the record that ties it to one."""
        day_phases = """
            INNER JOIN DM_REPORT_JOURNAL crj
                ON crj.report_journal_id = r.report_journal_id
            INNER JOIN DM_REPORT_JOURNAL rj
                ON rj.well_id = r.well_id
                AND rj.event_id = crj.event_id
                AND rj.date_report = crj.date_report
            INNER JOIN DM_DAILY d
                ON d.report_journal_id = rj.report_journal_id
            INNER JOIN DM_ACTIVITY act
                ON act.well_id = d.well_id
                AND act.daily_id = d.daily_id
            WHERE
                r.well_id = ?
                AND act.activity_phase IS NOT NULL
        """
        sql = f"""
            SELECT DISTINCT 'casing' AS record, r.assembly_id AS id, act.activity_phase
            FROM DM_CASING r
            {day_phases}
            UNION
            SELECT DISTINCT 'cement' AS record, r.cement_job_id AS id, act.activity_phase
            FROM CD_CEMENT_JOB r
            {day_phases}
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id, well_id))

    async def fetch_logs(self, well_id: str) -> list[dict]:
        """Wireline logging jobs: type, reason, contractor and engineer, start and end, hours logging, length
        logged (ft) and the hours lost waiting for the unit, to electronics or for other reasons."""
        sql = """
            SELECT
                log_id,
                event_id,
                job_type,
                reason,
                contractor,
                engineer,
                start_date,
                end_date,
                total_logging_time,
                total_logged,
                lost_time_late_arrival,
                lost_time_electronic,
                lost_time_wot
            FROM DM_LOG
            WHERE well_id = ?
            ORDER BY start_date
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_log_runs(self, well_id: str) -> list[dict]:
        """Each logging job's runs: tool string, interval (feet from the well's datum), length logged (ft),
        rig-up to rig-down times, hours and hours lost, and the crew's comment."""
        sql = """
            SELECT
                log_id,
                run_number,
                service,
                md_top,
                md_base,
                interval_logged,
                rig_up,
                run_in,
                sonde_up,
                rig_down,
                total_time,
                log_lost,
                bh_temp,
                comments
            FROM DM_LOG_INTERVAL
            WHERE well_id = ?
            ORDER BY log_id, run_number
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_log_services(self, well_id: str) -> list[dict]:
        """The measurements each logging job ran (GR, CBL, VDL…) and the company that ran them."""
        sql = """
            SELECT
                ls.log_id,
                ls.code,
                (SELECT MIN(lt.descripter) FROM PK.PK_LOGTYPE AS lt WHERE lt.log = ls.code) AS code_name,
                ls.description,
                ls.company
            FROM DM_LOG_SERVICE AS ls
            WHERE ls.well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_casing_strings(self, well_id: str) -> list[dict]:
        """Casing strings as run, from the assembly model rather than the tally.

        A string's joints are its ``CAS`` components: one row per component,
        each string's shallowest first, so a caller reads the sections of a
        combination string (two weights or grades) in running order. The
        string's shoe is its deepest ``md_base``. Only ``ACTUAL`` strings: the
        model also holds the designs (plan, prototype). Depths in feet, sizes
        in inches, weights in lb/ft.
        """
        sql = """
            SELECT
                ca.assembly_id,
                ca.assembly_name,
                ca.date_report,
                ca.hole_size,
                cac.od_body,
                cac.approximate_weight,
                cac.grade,
                cac.connection_name,
                cac.md_top - CASE
                    WHEN ca.md_assembly_top IS NULL AND ca.md_assembly_base IS NULL THEN COALESCE(ws.water_depth, 0)
                    ELSE 0
                END AS md_top,
                cac.md_base - CASE
                    WHEN ca.md_assembly_top IS NULL AND ca.md_assembly_base IS NULL THEN COALESCE(ws.water_depth, 0)
                    ELSE 0
                END AS md_base
            FROM CD_ASSEMBLY ca
            INNER JOIN CD_ASSEMBLY_COMP cac
                ON cac.well_id = ca.well_id
                AND cac.wellbore_id = ca.wellbore_id
                AND cac.assembly_id = ca.assembly_id
            LEFT JOIN CD_WELL_SOURCE ws
                ON ws.well_id = ca.well_id
            WHERE
                ca.well_id = ?
                AND ca.string_type = 'Casing'
                AND ca.phase = 'ACTUAL'
                AND cac.sect_type_code = 'CAS'
            ORDER BY ca.date_report, ca.assembly_id, cac.md_top
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_pipe_tally(self, well_id: str) -> list[dict]:
        """Joint-by-joint tally of every pipe string run in the well.

        One row per piece, so a 6 km string is ~450 rows and a whole well can
        exceed a thousand — ask for it when the question is about individual
        joints, not about a string's overall length.

        Reading it: ``cum_length`` is the depth at the **bottom** of each
        piece, so a piece spans ``cum_length - length`` to ``cum_length``.
        A null ``joint_number`` marks a piece with a function rather than a
        place in the string's numbering — shoe, float collar, pup, crossover,
        marker joint — and ``comp_name``/``description`` say which.
        ``assembly_name`` is the operator's own string name; there is no fixed
        vocabulary, so read it as given rather than matching on it.

        The flags are sparse by design — ``centralize``, ``is_out`` and
        ``is_replaced`` are set only on the pieces they apply to, so a null is
        a "no", not a gap. Per-joint serial numbers and connection types are
        not selected: the one reference tenant filled them on 5 and 1 rows out
        of 158,328, and every null still costs the model a key on every row.
        """
        sql = """
            SELECT
                a.assembly_name,
                a.string_type,
                r.run_tally_type,
                r.date_report,
                r.tally_by,
                r.is_top_down,
                t.sequence_no,
                t.joint_number,
                t.length,
                t.cum_length,
                t.is_out,
                t.is_replaced,
                t.centralize,
                t.letter_code,
                t.comments,
                d.comp_name,
                d.description,
                d.nominal_size,
                d.weight,
                d.grade,
                d.range,
                d.id_drift,
                t.event_id
            FROM DM_PIPE_TALLY t
            LEFT JOIN DM_PIPE_DATA d
                ON d.pipe_data_id = t.pipe_data_id
            LEFT JOIN DM_PIPE_RUN r
                ON r.pipe_run_id = t.pipe_run_id
            LEFT JOIN CD_ASSEMBLY a
                ON a.assembly_id = r.assembly_id
            WHERE t.well_id = ?
            ORDER BY r.date_report, t.cum_length
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_bha(self, well_id: str) -> list[dict]:
        sql = """
            SELECT
                ca.assembly_name,
                cbcb.bit_size,
                cbcb.iadc_code,
                cbcb.bit_no,
                cbcb.rerun_no,
                cbcb.hours_on_bit,
                dbr.md_in,
                dbr.md_out,
                dbr.purpose,
                dbr.date_in,
                dbr.date_out,
                ca.length_total AS bha_length,
                CONCAT(cbcb.iadc_inner,'-',cbcb.iadc_outer,'-',cbcb.iadc_dull,'-',cbcb.iadc_location,'-',cbcb.iadc_bearing,'-',cbcb.iadc_gauge,'-',cbcb.iadc_other,'-',cbcb.iadc_reason_pulled) AS dull_grading,
                cbcb.iadc_reason_pulled AS reason_pulled,
                (SELECT MIN(r.reason) FROM PK.PK_REASON AS r WHERE r.reascode = cbcb.iadc_reason_pulled) AS reason_pulled_name,
                dbr.daily_sliding_footage,
                dbr.daily_rotating_footage,
                dbr.daily_sliding_hours,
                dbr.daily_rotating_hours,
                ca.event_id
            FROM DM_BHA_RUN AS dbr
            LEFT JOIN CD_BHA_COMP_BIT AS cbcb
                ON cbcb.assembly_id = dbr.assembly_id
            LEFT JOIN CD_ASSEMBLY AS ca
                ON ca.assembly_id = dbr.assembly_id
            WHERE dbr.well_id = ?
            ORDER BY dbr.date_in
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_bha_components(self, well_id: str) -> list[dict]:
        """The components of every assembly a BHA run used; designs, casing and tubing
        strings share CD_ASSEMBLY but no BHA run points at them."""
        sql = """
            SELECT
                ca.assembly_name,
                cac.comp_name,
                cac.comp_type_code,
                cac.sect_type_code,
                cac.catalog_key_desc,
                cac.description,
                cac.od_body,
                cac.id_body,
                cac.length,
                ROUND(cac.md_top, 2) AS md_top,
                ROUND(cac.md_base, 2) AS md_base,
                cac.tfa,
                cac.max_bend,
                cac.blade_length,
                cac.joints,
                cac.sequence_no,
                ca.event_id
            FROM CD_ASSEMBLY_COMP cac
            JOIN CD_ASSEMBLY ca ON ca.assembly_id = cac.assembly_id
            WHERE ca.assembly_id IN (SELECT assembly_id FROM DM_BHA_RUN WHERE well_id = ?)
            ORDER BY ca.assembly_name, ca.assembly_id, cac.sequence_no, cac.assembly_comp_id
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_fluids(self, well_id: str) -> list[dict]:
        sql = """
            SELECT
                fluid_name,
                type_mud_system,
                mud_supplier,
                density,
                plastic_viscosity,
                yield_point,
                gels_10_sec,
                gels_10_min,
                gels_30_min,
                ph,
                percent_water,
                percent_oil,
                api_water_loss,
                hthp_water_loss,
                filter_cake,
                mbt,
                conc_cl,
                conc_ca,
                viscosity_funnel,
                md_mud_sample,
                check_date,
                event_id
            FROM CD_FLUID
            WHERE well_id = ?
            ORDER BY md_mud_sample ASC, create_date ASC
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_cement(self, well_id: str) -> list[dict]:
        sql = """
            SELECT
                job_desc,
                job_type,
                contractor,
                contractor_foreman,
                job_start_date,
                job_end_date,
                woc,
                toc_md,
                toc_tvd,
                toc_locate_method,
                cbl_quality,
                cet_quality,
                shoe_test_press,
                casing_test_press,
                casing_test_duration,
                bottom_hole_temperature,
                geothermal_gradient,
                surface_ground_temp,
                md_float,
                tvd_float,
                rat_hole_length,
                is_zone_isolated,
                is_toc_sufficient,
                num_squeezes,
                pipe_movement_desc,
                cement_job_note,
                assembly_id,
                event_id,
                cement_job_id
            FROM CD_CEMENT_JOB
            WHERE well_id = ?
            ORDER BY job_start_date ASC
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_cement_stages(self, well_id: str) -> list[dict]:
        """Each cement job's stages: the interval cemented, the circulation before it, the plug and the returns.
        Depths in feet from the well's datum, rates as entered (gpm), pressures psi, WOC hours."""
        sql = """
            SELECT
                cement_job_id,
                stage_no,
                stage_type,
                md_top,
                md_base,
                tvd_top,
                tvd_base,
                hole_size,
                circ_duration_before,
                circ_flowrate,
                circ_press,
                casing_pressure_initial,
                casing_pressure_final,
                primary_pressure_prior_bump,
                primary_pressure_bump,
                is_top_plug_used,
                is_plug_bumped,
                is_primary_float_held,
                returns,
                primary_volume_returns,
                woc_time
            FROM CD_CEMENT_STAGE
            WHERE well_id = ?
            ORDER BY cement_job_id, stage_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_cement_fluids(self, well_id: str) -> list[dict]:
        """Each cement job's fluids in pumping order: spacers, slurries and displacement, with density (ppg),
        yield (ft3/sk), volume (bbl), sacks, excess (%), rheology and the TVD interval each slurry covers (feet
        from the well's datum)."""
        sql = """
            SELECT
                cement_job_id,
                cement_fluid_id,
                sequence_no,
                fluid_name,
                fluid_type,
                slurry_purpose,
                slurry_class,
                slurry_density,
                density,
                slurry_yield,
                mix_water_ratio,
                vol_slurry,
                sacks_used,
                excess_slurry_percent,
                pv,
                yp,
                gels_10_sec,
                gels_10_min,
                slurry_top_tvd,
                slurry_base_tvd
            FROM CD_CEMENT_FLUID
            WHERE well_id = ?
            ORDER BY cement_job_id, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_cement_additives(self, well_id: str) -> list[dict]:
        """The additives of each cement fluid: name, type, concentration and amount, in the units entered."""
        sql = """
            SELECT
                cement_fluid_id,
                sequence_no,
                additive_name,
                additive_type,
                conc_additive,
                conc_unit_additive,
                additive_amount,
                additive_unit
            FROM CD_CEMENT_FLUID_ADD
            WHERE well_id = ?
            ORDER BY cement_fluid_id, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_npt_events(self, well_id: str) -> list[dict]:
        """NPT events. ``npt_net_time`` is the operator's own accounting, bounded
        by the event window — an event cannot bill more time than it lasted.

        ``npt_total_cost_net`` is the operator's valuation, normally net hours
        times ``failure_day_cost`` / 24: an estimate at the day rate entered on
        the event, not an invoice. Where no day rate was entered the cost is
        zero, so a zero next to hours means "not valued", not "free".

        Each ``*_name`` is the code's name in the operator's picklist (the ``PK``
        schema), null when the picklist doesn't have the code. The detail is named only
        under its own cause: a detail code filed under another cause names
        something else in the picklist. ``npt_desc_cause_code`` is the cause the
        picklist files the detail under, the event's own when it is one of them, null when
        the picklist doesn't have the code.

        Placement is the caller's: ``first_activity_id`` points at the activity
        the event began on. Resolving it here means joining the activity log and
        carrying an ntext description through that join, which costs ~25 s a well
        on a remote tenant against 0.6 s without it.
        """
        sql = """
            SELECT
                ef.failure_title,
                ef.failure_description,
                ef.date_failure_start,
                ef.date_failure_end,
                ef.failure_duration,
                ef.failure_depth,
                ef.npt_cause_code,
                (SELECT MIN(c.code_desc) FROM PK.PK_NPT_CAUSE AS c WHERE c.code = ef.npt_cause_code) AS npt_cause_name,
                ef.npt_desc_code,
                (SELECT MIN(d.code_desc) FROM PK.PK_NPT_DESC AS d
                    WHERE d.code = ef.npt_desc_code AND d.code_parent_code = ef.npt_cause_code) AS npt_desc_name,
                (SELECT TOP 1 d.code_parent_code FROM PK.PK_NPT_DESC AS d WHERE d.code = ef.npt_desc_code
                    ORDER BY CASE WHEN d.code_parent_code = ef.npt_cause_code THEN 0 ELSE 1 END, d.code_parent_code) AS npt_desc_cause_code,
                ef.npt_duration_type,
                (SELECT MIN(t.code_desc) FROM PK.PK_NPT AS t WHERE t.code = ef.npt_duration_type) AS npt_duration_type_name,
                ef.failure_type,
                (SELECT MIN(f.code_desc) FROM PK.PK_EQUIP_FAILURE_TYPE AS f WHERE f.code = ef.failure_type) AS failure_type_name,
                ef.failure_location,
                (SELECT MIN(l.code_desc) FROM PK.PK_NPT_LOCATION AS l WHERE l.code = ef.failure_location) AS failure_location_name,
                ef.npt_operation_type,
                CASE
                    WHEN ef.date_failure_start IS NOT NULL
                     AND ef.date_failure_end > ef.date_failure_start
                     AND ef.npt_net_time > DATEDIFF(SECOND, ef.date_failure_start, ef.date_failure_end) / 3600.0
                    THEN DATEDIFF(SECOND, ef.date_failure_start, ef.date_failure_end) / 3600.0
                    ELSE ef.npt_net_time
                END AS npt_net_time,
                ef.npt_nested_time,
                ef.npt_level,
                ef.equip_fail_type,
                ef.contractor_name,
                ef.npt_total_cost_net,
                ef.failure_total_cost,
                ef.failure_day_cost,
                ef.event_id,
                ef.first_activity_id,
                ef.last_activity_id
            FROM DM_OPER_EQUIP_FAIL ef
            WHERE ef.well_id = ?
            ORDER BY ef.date_failure_start
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_mud_products(self, well_id: str) -> list[dict]:
        sql = """
            SELECT
                product_name,
                unit_price,
                unit_size,
                unit_measure,
                date_first_used,
                mud_function,
                event_id,
                sequence_no
            FROM DM_MUD_PRODUCT
            WHERE well_id = ?
            ORDER BY date_first_used, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_solids_control(self, well_id: str) -> list[dict]:
        """Solids-control runs, both machines in one series.

        A hydrocyclone reports ``press_op``, a centrifuge ``rpm``; each branch
        pads the other's column with a typed NULL and ``equipment_type`` says
        which to read. The second branch is aliased to the first's output names
        so the UNION's positional pairing reads instead of counts.
        """
        sql = """
            SELECT
                'hydroclone' AS equipment_type,
                date_op,
                ROUND(md_op, 2) AS md_op,
                duration,
                density_feed,
                density_overflow,
                density_underflow,
                flowrate_feed,
                flowrate_overflow,
                flowrate_underflow,
                press_op,
                CAST(NULL AS FLOAT) AS rpm,
                event_id
            FROM DM_HYDROCLONE_OP
            WHERE well_id = ?
            UNION ALL
            SELECT
                'centrifuge'        AS equipment_type,
                date_op             AS date_op,
                ROUND(md_op, 2)     AS md_op,
                duration            AS duration,
                density_feed        AS density_feed,
                density_overflow    AS density_overflow,
                density_underflow   AS density_underflow,
                feed_flowrate       AS flowrate_feed,
                overflow_flowrate   AS flowrate_overflow,
                underflow_flowrate  AS flowrate_underflow,
                CAST(NULL AS FLOAT) AS press_op,
                rpm                 AS rpm,
                event_id            AS event_id
            FROM DM_CENTRIFUGE_OP
            WHERE well_id = ?
            ORDER BY date_op
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id, well_id))

    async def fetch_plan_operations(self, well_id: str) -> list[dict]:
        """Planned operations for the well, across every plan. ``well_plan_id``
        joins to :meth:`fetch_plan_headers`, which the caller picks from.
        ``step_no`` is the step's number in the program, the one the crew books
        each activity to in the activity's own ``step_no``."""
        sql = """
            SELECT
                well_plan_id,
                step_no,
                md_from,
                md_to,
                activity_memo,
                sequence_no,
                activity_phase,
                target_duration
            FROM DM_WELL_PLAN_OP
            WHERE
                well_id = ?
            ORDER BY sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_plan_headers(self, well_id: str) -> list[dict]:
        """One row per program filed against the well: what kind of job it is,
        which revision, when it was planned, and the event and AFE it was built
        for. Which one to draw is the caller's call — see the operations."""
        sql = """
            SELECT
                well_plan_id,
                job_type,
                version,
                planning_start_date,
                expected_work_start_date,
                event_id,
                afe_id
            FROM DM_WELL_PLAN
            WHERE
                well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_plan_costs(self, well_id: str) -> list[dict]:
        """What each planned step was budgeted, in money and time, across every plan.

        Rows pair one to one with :meth:`fetch_plan_operations` on
        ``(well_plan_id, sequence_no)``. ``afe_duration`` is in hours. A plan's
        ``afe_cost`` usually adds up to the AFE it was costed into (``afe_id``
        on :meth:`fetch_plan_headers`), but an edit made on one side only can
        leave them a few percent apart. The ``target_*`` pair is the plan's own
        target and is usually blank.
        """
        sql = """
            SELECT
                well_plan_id,
                sequence_no,
                afe_cost,
                afe_duration,
                target_cost,
                target_duration
            FROM DM_WELL_PLAN_HOLE_SECT
            WHERE
                well_id = ?
            ORDER BY well_plan_id, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_cost_lines(self, well_id: str) -> list[dict]:
        """Every money line booked against the well, one row per line of the daily cost report.

        A report's total is the sum of its lines. Rentals and rates are booked
        again on every day they run: each is that day's spend, not a duplicate.
        ``cost_group`` is the ledger account and the key to compare against an
        AFE, whose lines carry the same accounts; descriptions are free text on
        both sides and don't line up. No column states the currency reliably.
        """
        sql = """
            SELECT
                event_id,
                daily_id,
                cost_date,
                cost_group,
                description,
                item_description,
                vendor_name,
                item_quantity,
                item_unit,
                cost_per_item,
                cost_amount,
                afe_id
            FROM DM_DAILYCOST
            WHERE
                well_id = ?
            ORDER BY cost_date, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_daily_reports(self, well_id: str) -> list[dict]:
        """The well's daily reports: one row per report, with the supervisor's
        summary of the day in their own words and their plan for the next 24
        hours, written that same day: a plan, not what then happened.

        ``md_current`` is where the hole stood when the report closed, from the
        well's own datum like every other MD here. ``report_no`` is free text on
        some deployments.
        """
        sql = """
            SELECT
                daily_id,
                event_id,
                date_report,
                report_no,
                md_current,
                comment_summary,
                comment_forecast_24
            FROM DM_DAILY
            WHERE
                well_id = ?
            ORDER BY date_report
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_rigs(self, well_id: str) -> list[dict]:
        """The rigs that worked the well's events, one row per event-to-rig
        link: the rig's name, number and owner, and when it rigged up and was
        released. A well drilled in batches has one rig per campaign, and a
        rig can be linked more than once to the same event.
        """
        sql = """
            SELECT
                l.event_id,
                l.rig_id,
                r.rig_name,
                r.rig_no,
                r.rig_owner,
                o.date_rig_up,
                o.date_rig_released
            FROM DM_RIG_OPERATION_EVENT_LINK l
            JOIN DM_RIG_OPERATION o
                ON o.rig_operation_id = l.rig_operation_id
            JOIN CD_RIG r
                ON r.rig_id = l.rig_id
            WHERE
                l.well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_fluid_losses(self, well_id: str) -> list[dict]:
        """Mud lost per daily report, in bbl: downhole (``mud_lost_subsurface``,
        to the formation), at surface (``mud_lost_surface``: solids control,
        tripping, spills) and, of that, at the shakers. Each row carries its
        report's date, number and the depth the hole stood at.
        """
        sql = """
            SELECT
                l.event_id,
                l.daily_id,
                d.date_report,
                d.report_no,
                d.md_current,
                l.mud_lost_subsurface,
                l.mud_lost_surface,
                l.mud_lost_surface_shaker
            FROM DM_FLUID_LOSS l
            JOIN DM_DAILY d
                ON d.daily_id = l.daily_id
                AND d.well_id = l.well_id
            WHERE
                l.well_id = ?
            ORDER BY d.date_report
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_bit_operations(self, well_id: str) -> list[dict]:
        """Drilling parameters as reported per BHA run and daily report: the
        interval drilled (``md_top`` to ``md_base``), its hours and footage,
        ROP, weight on bit, rotary speed, torque, flow and standpipe pressure.
        Units as entered: MD ft, ROP ft/h, WOB klbf, flow gpm, pressure psi.
        A zero is usually a field left blank.
        """
        sql = """
            SELECT
                event_id,
                daily_id,
                bha_run_id,
                date_op,
                md_top,
                md_base,
                op_duration,
                op_progress,
                rop,
                wob_avg,
                rpm_avg,
                torque_avg,
                flowrate,
                pressure_standpipe
            FROM DM_BIT_OP
            WHERE
                well_id = ?
            ORDER BY date_op
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_bha_operations(self, well_id: str) -> list[dict]:
        """The same parameters as recorded on the BHA's own daily sheet, which
        some reports fill instead of the bit's: one row per BHA run and daily
        report, at ``md_op``. Units as :meth:`fetch_bit_operations`.
        """
        sql = """
            SELECT
                event_id,
                daily_id,
                bha_run_id,
                date_op,
                md_op,
                wob_avg,
                wob,
                rpm_rotating_avg,
                rpm,
                torque_on_bottom_avg,
                flow_rate,
                stand_pipe_pressure
            FROM DM_BHA_OP
            WHERE
                well_id = ?
            ORDER BY date_op
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_afes(self, well_id: str) -> list[dict]:
        """The AFEs linked to the well's events, one row per event-to-AFE link.

        Operators copy AFEs: one budget can sit under two events as two records
        with the same number, description and total, so a caller adding budgets
        up dedupes on those, not on ``afe_id``. ``currency_code`` is free text
        and often blank.
        """
        sql = """
            SELECT
                l.event_id,
                a.afe_id,
                a.afe_no,
                a.afe_desc,
                a.afe_total,
                a.estimated_days,
                a.currency_code
            FROM DM_AFE_EVENT_LINK l
            INNER JOIN DM_AFE a
                ON a.afe_id = l.afe_id
            WHERE
                l.well_id = ?
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_afe_lines(self, well_id: str) -> list[dict]:
        """The budget lines of every AFE linked to the well, each AFE once even
        when two of the well's events share it.

        ``afe_amount`` is the line's budget. Match lines to actuals on
        ``cost_group``, the ledger account: a line's ``cost_description`` can
        name a different item than its account, vendor and price do.
        """
        sql = """
            SELECT
                afe_id,
                sequence_no,
                cost_group,
                cost_description,
                vendor,
                item_cost,
                item_quantity,
                item_unit,
                afe_amount
            FROM DM_AFE_COST
            WHERE
                afe_id IN (SELECT afe_id FROM DM_AFE_EVENT_LINK WHERE well_id = ?)
            ORDER BY afe_id, sequence_no
        """
        return await self._driver.query(sql=self._compile(sql), params=(well_id,))

    async def fetch_billed_prices(self, since: Any) -> list[dict]:
        """Every unit price the fleet was billed since ``since``, one row per
        vendor, account, item, unit and price: how much was bought at it, on how
        many wells, and over which dates.

        An aggregate rather than the line log, so a caller can tell a price
        apart from the ones billed for the same item around it without reading
        every line in the tenant.
        """
        sql = """
            SELECT
                vendor_name,
                cost_group,
                item_description,
                item_unit,
                cost_per_item,
                COUNT(*) AS line_count,
                COUNT(DISTINCT well_id) AS well_count,
                SUM(item_quantity) AS quantity,
                SUM(cost_amount) AS amount,
                MIN(cost_date) AS first_date,
                MAX(cost_date) AS last_date
            FROM DM_DAILYCOST
            WHERE
                cost_date >= ?
                AND cost_per_item IS NOT NULL
            GROUP BY vendor_name, cost_group, item_description, item_unit, cost_per_item
        """
        return await self._driver.query(sql=self._compile(sql), params=(since,))

    async def fetch_wells(self) -> list[dict]:
        """Every named well in the tenant. The name is trimmed, blank counts as
        missing, and the common name wins over the legal one; wells with
        neither are dropped: there is nothing to show or search for.

        Where the wellhead stands comes as EDM files it, in feet: ``coord_type``
        (0 slot, 1 local, 2 map, 3 latitude/longitude) says what ``geo_offset_east``
        and ``geo_offset_north`` hold, and ``slot_ew`` / ``slot_ns`` are the well's
        slot offset from its site's map coordinates (:meth:`fetch_sites`)."""
        sql = """
            SELECT
                well_id,
                COALESCE(
                    NULLIF(LTRIM(RTRIM(well_common_name)), ''),
                    NULLIF(LTRIM(RTRIM(well_legal_name)), '')
                ) AS name,
                field_name,
                site_id,
                well_operator,
                loc_country,
                loc_state,
                loc_county,
                target_formation,
                spud_date,
                water_depth,
                coord_type,
                geo_offset_east,
                geo_offset_north,
                slot_ew,
                slot_ns,
                CASE
                    WHEN well_id IN (SELECT well_id FROM DM_EVENT WHERE well_id IS NOT NULL) THEN 0
                    WHEN well_id IN (
                        SELECT well_id FROM CD_DEFINITIVE_SURVEY_HEADER
                        WHERE phase IN ('PLAN', 'ACTUAL') AND well_id IS NOT NULL
                    ) THEN 0
                    ELSE 1
                END AS is_prototype
            FROM CD_WELL_SOURCE
            WHERE COALESCE(
                NULLIF(LTRIM(RTRIM(well_common_name)), ''),
                NULLIF(LTRIM(RTRIM(well_legal_name)), '')
            ) IS NOT NULL
        """
        return await self._driver.query(sql=self._compile(sql), params=())

    async def fetch_npt_last_end(self, well_ids: list[str] | None = None) -> list[dict]:
        """Latest NPT-event end per well; the whole fleet when no ids are given.

        The one question a status check asks of NPT, answered as an aggregate:
        callers that only need "is this well still down" shouldn't read every
        event to find out.
        """
        where, params = "", ()
        if well_ids is not None:
            if not well_ids:
                return []
            where = f"WHERE well_id IN ({', '.join(['?'] * len(well_ids))})"
            params = tuple(well_ids)
        sql = f"""
            SELECT well_id, MAX(date_failure_end) AS last_fail_end
            FROM DM_OPER_EQUIP_FAIL
            {where}
            GROUP BY well_id
        """
        return await self._driver.query(sql=self._compile(sql), params=params)

    async def fetch_sites(self, site_ids: list[str] | None = None) -> list[dict]:
        """The sites wells stand on, a pad shared by the wells drilled from it or
        a single well's location; every site when no ids are given. With each, its
        map coordinates in feet, in a projection EDM's own setting can't be trusted for."""
        where, params = "", ()
        if site_ids is not None:
            if not site_ids:
                return []
            where = f"WHERE site_id IN ({', '.join(['?'] * len(site_ids))})"
            params = tuple(site_ids)
        sql = f"""
            SELECT site_id, site_name, geo_map_easting, geo_map_northing
            FROM CD_SITE_SOURCE
            {where}
        """
        return await self._driver.query(sql=self._compile(sql), params=params)

    async def search_wells_text(self, search_query: str) -> list[dict]:
        """Wells matching ``search_query`` on any name or identifier, or on the
        name of the site (pad) they stand on."""
        param = f"%{search_query}%"
        sql = """
            SELECT
                well_id, well_legal_name, well_common_name, well_uwi,
                field_name, site_id, well_operator,
                loc_country, loc_state, loc_county,
                spud_date, target_formation, is_offshore, well_purpose
            FROM CD_WELL_SOURCE
            WHERE (well_legal_name LIKE ?
               OR well_common_name LIKE ?
               OR field_name LIKE ?
               OR well_operator LIKE ?
               OR well_uwi LIKE ?
               OR well_id LIKE ?
               OR site_id IN (SELECT site_id FROM CD_SITE_SOURCE WHERE site_name LIKE ?))
               AND well_legal_name IS NOT NULL
            ORDER BY spud_date DESC
        """
        return await self._driver.query(sql=self._compile(sql), params=(param,) * 7)

    async def fetch_reference_well(self, well_id: str) -> dict | None:
        rows = await self._driver.query(
            sql=self._compile(
                "SELECT well_legal_name, field_name, target_formation, site_id "
                "FROM CD_WELL_SOURCE WHERE well_id = ?"
            ),
            params=(well_id,),
        )
        return rows[0] if rows else None

    async def search_offset_wells(
        self,
        *,
        reference_well_id: str,
        field_name: str | None,
        target_formation: str | None,
        max_wells: int,
        site_id: str | None = None,
    ) -> list[dict]:
        """Wells like the reference: in its field and formation, or on its site
        (pad) whatever they are filed under; the pad's first, then the latest spud."""
        where = ["well_legal_name IS NOT NULL", "well_id != ?"]
        params: list[str] = [reference_well_id]
        similar, similar_params = [], []
        if field_name:
            similar.append("field_name = ?")
            similar_params.append(field_name)
        if target_formation:
            similar.append("target_formation = ?")
            similar_params.append(target_formation)
        if site_id and similar:
            where.append(f"(site_id = ? OR ({' AND '.join(similar)}))")
            params += [site_id, *similar_params]
        else:
            where += similar
            params += similar_params
        order = "spud_date DESC"
        if site_id:
            order = "CASE WHEN site_id = ? THEN 0 ELSE 1 END, spud_date DESC"
            params.append(site_id)
        sql = f"""
            SELECT TOP {int(max_wells)}
                well_id, well_legal_name, well_common_name,
                field_name, site_id, well_operator,
                loc_country, loc_state, loc_county,
                spud_date, target_formation, is_offshore, well_purpose
            FROM CD_WELL_SOURCE
            WHERE {' AND '.join(where)}
            ORDER BY {order}
        """
        return await self._driver.query(sql=self._compile(sql), params=tuple(params))

    async def get_well_names(self, well_ids: list[str]) -> dict[str, str]:
        """well_id → legal name, for the ids that have one. One query however many
        wells are asked for."""
        if not well_ids:
            return {}
        placeholders = ", ".join(["?"] * len(well_ids))
        rows = await self._driver.query(
            sql=self._compile(
                f"SELECT well_id, well_legal_name FROM CD_WELL_SOURCE "
                f"WHERE well_id IN ({placeholders})"
            ),
            params=tuple(well_ids),
        )
        return {r["well_id"]: r["well_legal_name"] for r in rows if r.get("well_legal_name")}

    async def apply_spud_fallback(self, rows: list[dict]) -> None:
        needs_fallback = [r for r in rows if r.get("spud_date") is None]

        if not needs_fallback:
            return

        well_ids = list({r["well_id"] for r in needs_fallback if r.get("well_id")})
        if not well_ids:
            return

        placeholders = ",".join(["?"] * len(well_ids))
        fallback_rows = await self._driver.query(
            sql=self._compile(
                "SELECT well_id, MIN(time_from) AS first_activity "
                f"FROM DM_ACTIVITY WHERE well_id IN ({placeholders}) GROUP BY well_id"
            ),
            params=tuple(well_ids),
        )
        fallback_map = {
            r["well_id"]: r["first_activity"]
            for r in fallback_rows
            if r.get("first_activity") is not None
        }
        for r in needs_fallback:
            resolved = fallback_map.get(r.get("well_id"))
            if resolved is not None:
                r["spud_date"] = resolved
