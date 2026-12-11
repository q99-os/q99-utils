"""What every quantum computer integration speaks, whatever the vendor."""

from __future__ import annotations

from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, Field


class JobStatus(StrEnum):
    """QDMI's job states; every vendor's states map onto these."""

    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    DONE = "DONE"
    CANCELED = "CANCELED"
    FAILED = "FAILED"


class JobRef(BaseModel):
    """What is kept to ask about a submitted job later."""

    device_id: str
    vendor_job_id: str
    shots: int = Field(gt=0)


class JobResult(BaseModel):
    """A finished job's measurements.

    ``counts`` keys are in Qiskit bit order: the rightmost character is qubit 0.
    """

    counts: dict[str, int]
    shots: int
    status: JobStatus


@runtime_checkable
class QPUInterface(Protocol):
    """Runs programs on a vendor's quantum computers (or a simulator).

    A job can wait hours in a vendor's queue, so submitting and collecting are
    separate calls: keep the ``JobRef`` and ask again later.
    """

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef: ...

    async def get_status(self, job: JobRef) -> JobStatus: ...

    async def get_result(self, job: JobRef) -> JobResult: ...


__all__ = ["JobRef", "JobResult", "JobStatus", "QPUInterface"]
