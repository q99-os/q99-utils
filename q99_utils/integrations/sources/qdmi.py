"""Quantum computers and simulators reached through MQT Core's QDMI driver.

Needs the ``quantum`` extra. MQT Core's calls block, so each one runs in a
worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Protocol

from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.context import IntegrationContext
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.core.qpu import DeviceInfo, JobRef, JobResult, JobStatus, QPUIntegration
from q99_utils.integrations.core.registry import register
from q99_utils.logger import get_logger
from q99_utils.um_sdk import UserManagerSDK

logger = get_logger(__name__)


class QDMIDevice(Protocol):
    """What the integration needs from an opened device. MQT's devices have it."""

    def name(self) -> str: ...

    def qubits_num(self) -> int: ...

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]: ...

    def submit_job(self, program: str, program_format: qdmi.ProgramFormat, num_shots: int) -> qdmi.Job: ...


class QDMIDriver(Protocol):
    """Lists the installed devices and opens them. MQT's ``qdmi.builtin_driver`` is one."""

    def registered_device_ids(self) -> list[str]: ...

    def open_device(self, device_id: str) -> QDMIDevice: ...


# How MQT reports a device's refusal: RuntimeError, except "invalid argument"
# (ValueError) and "out of range" (IndexError).
_DEVICE_ERRORS = (RuntimeError, ValueError, IndexError)

_STATES_OF_A_JOB_THAT_HAS_ENDED = {qdmi.Job.Status.DONE, qdmi.Job.Status.FAILED, qdmi.Job.Status.CANCELED}

# How the error describes a job that has no result: one that ended without
# one, or, in any other state, one that is still on its way.
_DESCRIPTION_OF_JOBS_THAT_ENDED_WITHOUT_A_RESULT = {
    qdmi.Job.Status.FAILED: "failed",
    qdmi.Job.Status.CANCELED: "was cancelled",
}
_DESCRIPTION_OF_A_JOB_STILL_ON_ITS_WAY = "is not done yet"


@register(SourceEnum.qdmi)
class QDMIIntegration(QPUIntegration):
    def __init__(
        self,
        source: SourceEnum,
        um_sdk: UserManagerSDK,
        context: IntegrationContext | None = None,
        driver: QDMIDriver = qdmi.builtin_driver,
    ) -> None:
        """``driver`` lists and opens the devices. Tests pass a stub only for cases MQT can't create.

        The default, MQT's ``builtin_driver``, opens only the device asked for.
        MQT also has ``qdmi.open_device``, but that one starts every installed
        device, and the Braket device then waits a long time looking for AWS
        credentials.
        """
        super().__init__(source=source, um_sdk=um_sdk, context=context)
        self._devices = InstalledDevices(driver)
        self._jobs = InMemoryJobRegistry()

    async def list_devices(self) -> list[DeviceInfo]:
        """Opens every installed device, one at a time, to describe it."""
        devices = await asyncio.to_thread(self._devices.describe_all)
        runnable = sum(device.runnable for device in devices)
        logger.info("Found %s QDMI devices, %s can run jobs", len(devices), runnable)
        return devices

    async def get_device(self, device_id: str) -> DeviceInfo:
        return await asyncio.to_thread(self._devices.describe, device_id)

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send an OpenQASM 3 program. Returns right away, before the program runs."""
        # JobRef checks shots too, but only after the job has reached the device.
        if shots <= 0:
            raise ValueError(f"shots must be positive, got {shots}")
        job = await asyncio.to_thread(self._devices.submit, device_id, program, shots)
        ref = JobRef(device_id=device_id, vendor_job_id=str(job.id), shots=shots)
        self._jobs.keep(ref, job)
        logger.info("Submitted job %s to %s with %s shots", ref.vendor_job_id, device_id, shots)
        return ref

    async def get_status(self, job: JobRef) -> JobStatus:
        status = await _call_mqt_translating_errors(job, self._jobs.find(job).check, "could not be checked")
        if status == qdmi.Job.Status.FAILED:
            logger.warning("Job %s on %s failed", job.vendor_job_id, job.device_id)
        return JobStatus(status.name)

    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a job whose status is DONE."""
        live_job = self._jobs.find(job)
        # Checked first: MQT's error for a job without counts doesn't say why.
        status = await _call_mqt_translating_errors(job, live_job.check, "could not be checked")
        if status != qdmi.Job.Status.DONE:
            job_situation = _DESCRIPTION_OF_JOBS_THAT_ENDED_WITHOUT_A_RESULT.get(
                status, _DESCRIPTION_OF_A_JOB_STILL_ON_ITS_WAY
            )
            raise IntegrationError(f"Job {job.vendor_job_id} on {job.device_id} {job_situation}: it has no result.")
        counts = await _call_mqt_translating_errors(
            job, live_job.get_counts, "is done, but its result could not be read"
        )
        logger.info("Read the result of job %s on %s: %s outcomes", job.vendor_job_id, job.device_id, len(counts))
        return JobResult(counts=dict(counts))

    async def cancel(self, job: JobRef) -> None:
        """Stops the job. A job that has already ended is left as it ended."""
        live_job = self._jobs.find(job)
        try:
            await asyncio.to_thread(live_job.cancel)
        except _DEVICE_ERRORS as exc:
            # MQT refuses to cancel a job that has ended, and it may have ended
            # a moment ago, so only now do we ask.
            status = await _call_mqt_translating_errors(job, live_job.check, "could not be checked")
            if status not in _STATES_OF_A_JOB_THAT_HAS_ENDED:
                raise IntegrationError(
                    f"Job {job.vendor_job_id} on {job.device_id} could not be cancelled: {exc}"
                ) from exc
            logger.info("Job %s on %s had already ended %s", job.vendor_job_id, job.device_id, status.name)
            return
        logger.info("Cancelled job %s on %s", job.vendor_job_id, job.device_id)


async def _call_mqt_translating_errors[Answer](job: JobRef, call: Callable[[], Answer], failure: str) -> Answer:
    """Runs a blocking MQT call about a job in a worker thread.

    MQT's errors become an ``IntegrationError`` that names the job and its
    device, says what ``failure`` happened, and keeps MQT's message.
    """
    try:
        return await asyncio.to_thread(call)
    except _DEVICE_ERRORS as exc:
        raise IntegrationError(f"Job {job.vendor_job_id} on {job.device_id} {failure}: {exc}") from exc


class InstalledDevices:
    """The QDMI devices installed with MQT Core, opened through its driver.

    Every method blocks while MQT opens a device: call them in a worker thread.
    """

    def __init__(self, driver: QDMIDriver) -> None:
        self._driver = driver

    def describe(self, device_id: str) -> DeviceInfo:
        device = self._open(device_id)
        return DeviceInfo(
            id=device_id,
            name=device.name(),
            num_qubits=device.qubits_num(),
            runnable=_can_run_jobs(device),
        )

    def describe_all(self) -> list[DeviceInfo]:
        """Opens every installed device, one at a time. One that won't open is left out."""
        devices = []
        for device_id in self._driver.registered_device_ids():
            try:
                devices.append(self.describe(device_id))
            except IntegrationError as exc:
                # One broken device mustn't hide the others, but someone should hear about it.
                logger.warning("Left QDMI device %s out of the list: %s", device_id, exc, exc_info=True)
        return devices

    def submit(self, device_id: str, program: str, shots: int) -> qdmi.Job:
        device = self._open(device_id)
        # Checked first: MQT would refuse with just "Setting programs".
        if not _can_run_jobs(device):
            raise IntegrationError(f"QDMI device {device_id!r} only describes a chip: it can't run jobs.")
        try:
            return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)
        except _DEVICE_ERRORS as exc:
            raise IntegrationError(f"QDMI device {device_id!r} did not accept the job: {exc}") from exc

    def _open(self, device_id: str) -> QDMIDevice:
        """``ResourceNotFound`` if the device isn't installed, ``IntegrationError`` if it won't open."""
        # Checked against the installed devices, so we never have to read MQT's error text.
        if device_id not in self._driver.registered_device_ids():
            raise ResourceNotFound(f"No QDMI device {device_id!r}.")
        try:
            return self._driver.open_device(device_id)
        except _DEVICE_ERRORS as exc:
            raise IntegrationError(f"QDMI device {device_id!r} could not be opened: {exc}") from exc


def _can_run_jobs(device: QDMIDevice) -> bool:
    # Our submit always sends OpenQASM 3. A device without it only describes a chip.
    return qdmi.ProgramFormat.QASM3 in device.supported_program_formats()


class InMemoryJobRegistry:
    """The live handles of the jobs this integration submitted, to check on them later.

    Kept by device and vendor job id, because two devices can hand out the
    same job id. They don't survive a restart.
    """

    def __init__(self) -> None:
        self._jobs: dict[tuple[str, str], qdmi.Job] = {}

    def keep(self, ref: JobRef, job: qdmi.Job) -> None:
        self._jobs[(ref.device_id, ref.vendor_job_id)] = job

    def find(self, ref: JobRef) -> qdmi.Job:
        try:
            return self._jobs[(ref.device_id, ref.vendor_job_id)]
        except KeyError:
            raise ResourceNotFound(f"No job {ref.vendor_job_id} on {ref.device_id}.") from None
