"""The interface every quantum computer integration implements, whatever the vendor."""

from __future__ import annotations

from abc import abstractmethod
from enum import StrEnum

from pydantic import BaseModel, Field

from q99_utils.integrations.core.source import SourceIntegrationInterface


class JobStatus(StrEnum):
    """The states a job goes through.

    They are QDMI's states; other vendors' states are translated to these.
    """

    CREATED = "CREATED"
    SUBMITTED = "SUBMITTED"
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    DONE = "DONE"
    CANCELED = "CANCELED"
    FAILED = "FAILED"


class DeviceInfo(BaseModel):
    """A quantum computer or simulator, and whether it can run jobs."""

    id: str
    name: str
    num_qubits: int
    # False for devices that only describe a chip: they can't run jobs.
    runnable: bool


class JobRef(BaseModel):
    """What you keep after submitting a job, to check on it or get its result later."""

    device_id: str
    vendor_job_id: str
    shots: int = Field(gt=0)


class JobResult(BaseModel):
    """The measurements of a finished job.

    ``counts`` says how many times each bitstring came up. Bitstrings use
    Qiskit's order: the rightmost character is qubit 0.
    """

    counts: dict[str, int]


class QPUIntegration(SourceIntegrationInterface):
    """Runs programs on a vendor's quantum computers, or on a simulator.

    A job can sit in a vendor's queue for hours, so sending it and getting its
    result are separate steps: ``submit`` returns a ``JobRef`` right away, and
    you use it later to check on the job.
    """

    @abstractmethod
    async def list_devices(self) -> list[DeviceInfo]:
        """Every device this integration can reach, and whether each can run jobs."""

    @abstractmethod
    async def get_device(self, device_id: str) -> DeviceInfo:
        """What the device is, and whether it can run jobs."""

    @abstractmethod
    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send a program to a device. Returns right away, before the program runs."""

    @abstractmethod
    async def get_status(self, job: JobRef) -> JobStatus:
        """The job's current state."""

    @abstractmethod
    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a job whose status is DONE."""

    @abstractmethod
    async def cancel(self, job: JobRef) -> None:
        """Stop the job."""


__all__ = ["DeviceInfo", "JobRef", "JobResult", "JobStatus", "QPUIntegration"]
