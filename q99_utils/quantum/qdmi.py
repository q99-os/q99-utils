"""QPUProvider over QDMI devices: the bundled DDSIM simulator and description-only devices for now.

Requires the ``quantum`` extra: ``pip install q99-utils[quantum]``.
"""

from __future__ import annotations

import asyncio
from typing import Any

from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.quantum import _driver
from q99_utils.quantum.types import DeviceInfo, JobRef, JobResult, JobStatus


_FINISHED = {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELED}


class QDMIProvider:
    """Runs OpenQASM 3 programs on QDMI devices.

    Job handles live in this object. A job it doesn't hold (e.g. after a restart)
    is looked up on its device by id; devices that can't do that (DDSIM) raise
    ``ResourceNotFound``. Nothing is ever submitted again.
    """

    def __init__(self) -> None:
        self._devices: dict[str, Any] = {}
        self._jobs: dict[str, Any] = {}

    async def list_devices(self) -> list[DeviceInfo]:
        ids = await asyncio.to_thread(_driver.device_ids)
        return [await self.get_device(device_id) for device_id in ids]

    async def get_device(self, device_id: str) -> DeviceInfo:
        device = await self._device(device_id)
        return DeviceInfo(**await asyncio.to_thread(_driver.describe, device))

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        device = await self._device(device_id)
        if not await asyncio.to_thread(_driver.program_formats, device):
            raise IntegrationError(f"Device {device_id} is description-only: it can't run jobs.")
        job = await asyncio.to_thread(_driver.submit_qasm3, device, program, shots)
        ref = JobRef(device_id=device_id, vendor_job_id=_driver.job_id(job), shots=shots)
        self._jobs[ref.vendor_job_id] = job
        return ref

    async def get_status(self, job: JobRef) -> JobStatus:
        return JobStatus(await asyncio.to_thread(_driver.job_status, await self._job(job)))

    async def get_result(self, job: JobRef) -> JobResult:
        status = await self.get_status(job)
        if status is JobStatus.FAILED:
            raise IntegrationError(f"Job {job.vendor_job_id} failed: it has no result.")
        if status is JobStatus.CANCELED:
            raise IntegrationError(f"Job {job.vendor_job_id} was canceled: it has no result.")
        if status is not JobStatus.DONE:
            raise IntegrationError(f"Job {job.vendor_job_id} has no result yet: it is {status}.")
        counts = await asyncio.to_thread(_driver.job_counts, await self._job(job))
        return JobResult(counts=counts, shots=job.shots, status=status)

    async def cancel(self, job: JobRef) -> JobStatus:
        try:
            await asyncio.to_thread(_driver.cancel, await self._job(job))
        except (RuntimeError, ValueError) as exc:
            # Cancelling a finished job raises; it simply keeps its final state.
            status = await self.get_status(job)
            if status in _FINISHED:
                return status
            raise IntegrationError(f"Job {job.vendor_job_id} could not be canceled: {exc}") from exc
        return await self.get_status(job)

    async def _device(self, device_id: str) -> Any:
        if device_id not in self._devices:
            if device_id not in await asyncio.to_thread(_driver.device_ids):
                raise ResourceNotFound(f"Unknown device {device_id}.")
            self._devices[device_id] = await asyncio.to_thread(_driver.open_device, device_id)
        return self._devices[device_id]

    async def _job(self, job: JobRef) -> Any:
        if job.vendor_job_id not in self._jobs:
            device = await self._device(job.device_id)
            try:
                found = await asyncio.to_thread(_driver.retrieve_job, device, job.vendor_job_id)
            except (RuntimeError, ValueError) as exc:
                raise ResourceNotFound(
                    f"Job {job.vendor_job_id} on {job.device_id} can't be found again: "
                    f"the device can't look jobs up by id ({exc}). It may still be running; "
                    "don't submit it again."
                ) from exc
            self._jobs[job.vendor_job_id] = found
        return self._jobs[job.vendor_job_id]


__all__ = ["QDMIProvider"]
