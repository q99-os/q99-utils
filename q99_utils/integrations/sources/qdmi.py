"""Quantum computers and simulators reached through MQT Core's QDMI driver.

Needs the ``quantum`` extra. MQT Core's calls block, so each one runs in a
worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio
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

    def retrieve_job_by_id(self, job_id: str) -> qdmi.Job: ...


class QDMIDriver(Protocol):
    """Lists the installed devices and opens them. MQT's ``qdmi.builtin_driver`` is one."""

    def registered_device_ids(self) -> list[str]: ...

    def open_device(self, device_id: str, *, token: str | None = None) -> QDMIDevice: ...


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


class SubmittedJobs:
    """The live handles of the jobs submitted in this process, a Repository.

    MQT can only be asked about a job through the handle it returned on submit.
    A job is found only by the credential that submitted it, and by its device
    as well as its id, because two devices can hand out the same id. The
    handles don't survive a restart.
    """

    def __init__(self) -> None:
        self._handles: dict[tuple[str | None, str, str], qdmi.Job] = {}

    def add(self, submitted_by: str | None, job: JobRef, handle: qdmi.Job) -> None:
        self._handles[(submitted_by, job.device_id, job.vendor_job_id)] = handle

    def find(self, submitted_by: str | None, job: JobRef) -> qdmi.Job:
        try:
            return self._handles[(submitted_by, job.device_id, job.vendor_job_id)]
        except KeyError:
            raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}.") from None


# One for the whole process: the engine builds a new integration for every call.
_JOBS_SUBMITTED_IN_THIS_PROCESS = SubmittedJobs()


@register(SourceEnum.qdmi)
class QDMIIntegration(QPUIntegration):
    def __init__(
        self,
        source: SourceEnum,
        um_sdk: UserManagerSDK,
        context: IntegrationContext | None = None,
        driver: QDMIDriver = qdmi.builtin_driver,
        submitted_jobs: SubmittedJobs = _JOBS_SUBMITTED_IN_THIS_PROCESS,
    ) -> None:
        """``driver`` lists and opens the devices. Tests pass a stub only for cases MQT can't create.

        The default, MQT's ``builtin_driver``, opens only the device asked for.
        MQT also has ``qdmi.open_device``, but that one starts every installed
        device, and the Braket device then waits a long time looking for AWS
        credentials.

        ``submitted_jobs`` keeps the job handles. The default is shared by every
        integration in the process, so one can follow a job another submitted.
        """
        super().__init__(source=source, um_sdk=um_sdk, context=context)
        self._driver = driver
        self._submitted_jobs = submitted_jobs

    async def list_devices(self) -> list[DeviceInfo]:
        """Opens every installed device, one at a time, to describe it."""
        devices = await asyncio.to_thread(_describe_all, self._driver)
        runnable = sum(device.runnable for device in devices)
        logger.info("Found %s QDMI devices, %s can run jobs", len(devices), runnable)
        return devices

    async def get_device(self, device_id: str) -> DeviceInfo:
        return await asyncio.to_thread(_describe, self._driver, device_id)

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send an OpenQASM 3 program. Returns right away, before the program runs."""
        # JobRef checks shots too, but only after the job has reached the device.
        if shots <= 0:
            raise ValueError(f"shots must be positive, got {shots}")
        token = await self._token()
        job = await asyncio.to_thread(_submit, self._driver, device_id, token, program, shots)
        ref = JobRef(device_id=device_id, vendor_job_id=str(job.id), shots=shots)
        self._submitted_jobs.add(self.credential_id, ref, job)
        logger.info("Submitted job %s to %s with %s shots", ref.vendor_job_id, device_id, shots)
        return ref

    async def get_status(self, job: JobRef) -> JobStatus:
        live_job = await self._job(job)
        status = await asyncio.to_thread(live_job.check)
        return JobStatus(status.name)

    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a job whose status is DONE."""
        live_job = await self._job(job)
        try:
            counts = await asyncio.to_thread(live_job.get_counts)
        except RuntimeError as exc:
            status = await asyncio.to_thread(live_job.check)
            job_situation = _DESCRIPTION_OF_JOBS_THAT_ENDED_WITHOUT_A_RESULT.get(
                status, _DESCRIPTION_OF_A_JOB_STILL_ON_ITS_WAY
            )
            raise IntegrationError(
                f"Job {job.vendor_job_id} on {job.device_id} {job_situation}: it has no result."
            ) from exc
        logger.info("Read the result of job %s on %s: %s outcomes", job.vendor_job_id, job.device_id, len(counts))
        return JobResult(counts=dict(counts))

    async def cancel(self, job: JobRef) -> None:
        live_job = await self._job(job)
        # MQT refuses to cancel a job that is done or failed.
        if await asyncio.to_thread(live_job.check) in _STATES_OF_A_JOB_THAT_HAS_ENDED:
            return
        await asyncio.to_thread(live_job.cancel)

    async def _token(self) -> str | None:
        """The caller's token for the device, so the vendor shows them only their own jobs.

        None when the call has no credential: the simulators need none.
        """
        if self.credential_id is None:
            return None
        return (await self.get_credentials()).api_key

    async def _job(self, job: JobRef) -> qdmi.Job:
        try:
            return self._submitted_jobs.find(self.credential_id, job)
        except ResourceNotFound:
            # Submitted before a restart, or by another process: ask its device.
            handle = await asyncio.to_thread(_look_up, self._driver, job, await self._token())
            self._submitted_jobs.add(self.credential_id, job, handle)
            return handle


def _open(driver: QDMIDriver, device_id: str, token: str | None) -> QDMIDevice:
    """The opened device. ``ResourceNotFound`` if it isn't installed, ``IntegrationError`` if it won't open."""
    # Checked against the installed devices, so we never have to read MQT's error text.
    if device_id not in driver.registered_device_ids():
        raise ResourceNotFound(f"No QDMI device {device_id!r}.")
    try:
        return driver.open_device(device_id, token=token)
    except _DEVICE_ERRORS as exc:
        raise IntegrationError(f"QDMI device {device_id!r} could not be opened: {exc}") from exc


def _describe(driver: QDMIDriver, device_id: str) -> DeviceInfo:
    # Describing a device doesn't use the caller's credentials yet.
    device = _open(driver, device_id, token=None)
    return DeviceInfo(
        id=device_id,
        name=device.name(),
        num_qubits=device.qubits_num(),
        runnable=_can_run_jobs(device),
    )


def _can_run_jobs(device: QDMIDevice) -> bool:
    # Our submit always sends OpenQASM 3. A device without it only describes a chip.
    return qdmi.ProgramFormat.QASM3 in device.supported_program_formats()


def _describe_all(driver: QDMIDriver) -> list[DeviceInfo]:
    devices = []
    for device_id in driver.registered_device_ids():
        try:
            devices.append(_describe(driver, device_id))
        except IntegrationError as exc:
            # One broken device mustn't hide the others, but someone should hear about it.
            logger.warning("Left QDMI device %s out of the list: %s", device_id, exc, exc_info=True)
    return devices


def _submit(driver: QDMIDriver, device_id: str, token: str | None, program: str, shots: int) -> qdmi.Job:
    device = _open(driver, device_id, token)
    # Checked first: MQT would refuse with just "Setting programs".
    if not _can_run_jobs(device):
        raise IntegrationError(f"QDMI device {device_id!r} only describes a chip: it can't run jobs.")
    try:
        return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)
    except _DEVICE_ERRORS as exc:
        raise IntegrationError(f"QDMI device {device_id!r} did not accept the job: {exc}") from exc


def _look_up(driver: QDMIDriver, job: JobRef, token: str | None) -> qdmi.Job:
    device = _open(driver, job.device_id, token)
    try:
        return device.retrieve_job_by_id(job.vendor_job_id)
    except _DEVICE_ERRORS as exc:
        # DDSIM, for one, can't look jobs up: "Retrieving job: Not supported."
        raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}: {exc}") from exc
