"""Quantum computers and simulators reached through MQT Core's QDMI driver.

Needs the ``quantum`` extra. MQT Core's calls block, so they run in a worker
thread.
"""

from __future__ import annotations

import asyncio
from typing import Any

from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.core.qpu import JobRef, JobResult, JobStatus
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.core.source import SourceIntegrationInterface


@register(SourceEnum.qdmi)
class QDMIIntegration(SourceIntegrationInterface):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Live job handles, by vendor job id. They don't survive a restart.
        self._jobs: dict[str, Any] = {}

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send an OpenQASM 3 program; returns at once, before it runs."""
        # Checked here, not only by JobRef: by then the job would already be on the device.
        if shots <= 0:
            raise ValueError(f"shots must be positive, got {shots}")
        job = await asyncio.to_thread(_submit, device_id, program, shots)
        ref = JobRef(device_id=device_id, vendor_job_id=str(job.id), shots=shots)
        self._jobs[ref.vendor_job_id] = job
        return ref

    async def get_status(self, job: JobRef) -> JobStatus:
        status = await asyncio.to_thread(self._job(job).check)
        return JobStatus(status.name)

    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a DONE job."""
        counts = await asyncio.to_thread(self._job(job).get_counts)
        return JobResult(counts=dict(counts))

    def _job(self, job: JobRef) -> Any:
        try:
            return self._jobs[job.vendor_job_id]
        except KeyError:
            raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}.", source="qdmi") from None


def _submit(device_id: str, program: str, shots: int) -> Any:
    # builtin_driver opens only this device; qdmi.open_device would start every
    # installed one, and Braket's then waits on the AWS metadata service.
    try:
        device = qdmi.builtin_driver.open_device(device_id)
    except RuntimeError as exc:
        raise IntegrationError(f"QDMI device {device_id!r} could not be opened: {exc}") from exc
    return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)
