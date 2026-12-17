"""Quantum computers and simulators reached through MQT Core's QDMI driver.

Needs the ``quantum`` extra. MQT Core's calls block, so each one runs in a
worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio

from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.context import IntegrationContext
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.core.qpu import JobRef, JobResult, JobStatus, QPUIntegration
from q99_utils.integrations.core.registry import register
from q99_utils.um_sdk import UserManagerSDK


@register(SourceEnum.qdmi)
class QDMIIntegration(QPUIntegration):
    def __init__(
        self,
        source: SourceEnum,
        um_sdk: UserManagerSDK,
        context: IntegrationContext | None = None,
    ) -> None:
        super().__init__(source=source, um_sdk=um_sdk, context=context)
        # Live job handles, by device and vendor job id: two devices can hand
        # out the same job id. They don't survive a restart.
        self._jobs: dict[tuple[str, str], qdmi.Job] = {}

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send an OpenQASM 3 program. Returns right away, before the program runs."""
        # JobRef checks shots too, but only after the job has reached the device.
        if shots <= 0:
            raise ValueError(f"shots must be positive, got {shots}")
        job = await asyncio.to_thread(_submit, device_id, program, shots)
        ref = JobRef(device_id=device_id, vendor_job_id=str(job.id), shots=shots)
        self._jobs[(ref.device_id, ref.vendor_job_id)] = job
        return ref

    async def get_status(self, job: JobRef) -> JobStatus:
        status = await asyncio.to_thread(self._job(job).check)
        return JobStatus(status.name)

    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a job whose status is DONE."""
        counts = await asyncio.to_thread(self._job(job).get_counts)
        return JobResult(counts=dict(counts))

    def _job(self, job: JobRef) -> qdmi.Job:
        try:
            return self._jobs[(job.device_id, job.vendor_job_id)]
        except KeyError:
            raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}.") from None


def _submit(device_id: str, program: str, shots: int) -> qdmi.Job:
    # builtin_driver opens only this device; qdmi.open_device would start every
    # installed one, and Braket's then waits on the AWS metadata service.
    try:
        device = qdmi.builtin_driver.open_device(device_id)
    except RuntimeError as exc:
        raise IntegrationError(f"QDMI device {device_id!r} could not be opened: {exc}") from exc
    return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)
