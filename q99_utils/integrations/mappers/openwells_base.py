from abc import ABC, abstractmethod
from enum import StrEnum
from typing import Any


class SurveyPhase(StrEnum):
    """The pass a survey belongs to: the hole drilled, the design of record, or a design that stands in for one."""
    actual = "ACTUAL"
    plan = "PLAN"
    prototype = "PROTOTYPE"


class OpenWellsAgentMapper(ABC):
    """Backend-agnostic data access for OpenWells agent tools.

    Implementations translate logical fetch/search calls into backend-specific
    SQL. Each method returns plain ``list[dict]`` rows so callers (tools) can
    remain backend-agnostic.
    """

    @abstractmethod
    async def fetch_general(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_activities(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_activity_span(self, well_id: str) -> dict | None: ...

    @abstractmethod
    async def fetch_activity_days(self) -> list[dict]: ...

    @abstractmethod
    async def fetch_events(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_surveys(self, well_ids: list[str], phase: SurveyPhase | None = None) -> dict[str, list[dict]]: ...

    @abstractmethod
    async def fetch_depth_offset(self, well_id: str) -> float: ...

    @abstractmethod
    async def fetch_datum(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_formations(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_casing(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_casing_strings(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_casing_runs(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_report_day_phases(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_pipe_tally(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_bha(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_bha_components(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_fluids(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_cement(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_logs(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_log_runs(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_log_services(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_cement_stages(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_cement_fluids(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_cement_additives(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_npt_events(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_mud_products(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_solids_control(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_plan_operations(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_plan_headers(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_plan_costs(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_cost_lines(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_daily_reports(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_rigs(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_fluid_losses(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_bit_operations(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_bha_operations(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_afes(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_afe_lines(self, well_id: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_billed_prices(self, since: Any) -> list[dict]: ...

    @abstractmethod
    async def fetch_wells(self) -> list[dict]: ...

    @abstractmethod
    async def fetch_npt_last_end(self, well_ids: list[str] | None = None) -> list[dict]: ...

    @abstractmethod
    async def fetch_sites(self, site_ids: list[str] | None = None) -> list[dict]: ...

    @abstractmethod
    async def search_wells_text(self, search_query: str) -> list[dict]: ...

    @abstractmethod
    async def fetch_reference_well(self, well_id: str) -> dict | None: ...

    @abstractmethod
    async def search_offset_wells(
        self,
        *,
        reference_well_id: str,
        field_name: str | None,
        target_formation: str | None,
        max_wells: int,
        site_id: str | None = None,
    ) -> list[dict]: ...

    @abstractmethod
    async def get_well_names(self, well_ids: list[str]) -> dict[str, str]: ...

    @abstractmethod
    async def apply_spud_fallback(self, rows: list[dict]) -> None: ...
