"""The values every quantum provider speaks, whatever the vendor."""

from __future__ import annotations

from enum import StrEnum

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


class DeviceInfo(BaseModel):
    """What a device is and whether it can run jobs."""

    id: str
    name: str
    num_qubits: int
    native_gates: list[str]
    # Pairs of connected qubits; None means every qubit connects to every other.
    coupling_map: list[tuple[int, int]] | None
    program_formats: list[str]
    # False for description-only devices: compile targets that can't run jobs.
    runnable: bool


class JobRef(BaseModel):
    """What is kept to find a submitted job again."""

    device_id: str
    vendor_job_id: str
    shots: int = Field(gt=0)


class JobResult(BaseModel):
    """A finished job's measurements.

    ``counts`` keys are always in Qiskit bit order: the rightmost character is qubit 0.
    """

    counts: dict[str, int]
    shots: int
    status: JobStatus


__all__ = ["DeviceInfo", "JobRef", "JobResult", "JobStatus"]
