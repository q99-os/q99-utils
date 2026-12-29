"""Quantum computers and simulators reached through MQT Core's QDMI driver.

Needs the ``quantum`` extra. MQT Core's calls block, so each one runs in a
worker thread to keep the event loop free.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Generator
from contextlib import contextmanager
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


# The errors MQT raises when a device or a job refuses something: mostly
# RuntimeError, ValueError for "invalid argument", IndexError for "out of range".
_MQT_ERRORS = (RuntimeError, ValueError, IndexError)

_ENDED = {qdmi.Job.Status.DONE, qdmi.Job.Status.FAILED, qdmi.Job.Status.CANCELED}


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
        MQT's other way in, ``qdmi.Session`` (``qdmi.open_device`` before 4.3),
        sets up the whole driver at once. On 4.2.1 that started every installed
        device, and the Braket device then waited a long time looking for AWS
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
        mqt_job = await asyncio.to_thread(self._devices.submit, device_id, program, shots)
        job = JobRef(device_id=device_id, vendor_job_id=str(mqt_job.id), shots=shots)
        self._jobs.keep(job, mqt_job)
        logger.info("Submitted job %s to %s with %s shots", job.vendor_job_id, device_id, shots)
        return job

    # In the methods below, ``job`` is the host's JobRef, and ``mqt_job`` is
    # MQT's handle for the same job, which we keep in memory.

    async def get_status(self, job: JobRef) -> JobStatus:
        status = await _status_of(job, self._jobs.find(job))
        if status == qdmi.Job.Status.FAILED:
            logger.warning("Job %s on %s failed", job.vendor_job_id, job.device_id)
        return JobStatus(status.name)

    async def get_result(self, job: JobRef) -> JobResult:
        """The measurements of a job whose status is DONE."""
        mqt_job = self._jobs.find(job)
        # We check the status first, because MQT's error for a job without
        # counts doesn't say why it has none.
        status = await _status_of(job, mqt_job)
        if status != qdmi.Job.Status.DONE:
            raise IntegrationError(f"{_job_name(job)} {_why_there_is_no_result(status)}: it has no result.")

        counts = await _call_mqt_translating_errors(
            job, mqt_job.get_counts, "is done, but its result could not be read"
        )
        logger.info("Read the result of job %s on %s: %s outcomes", job.vendor_job_id, job.device_id, len(counts))
        return JobResult(counts=dict(counts))

    async def cancel(self, job: JobRef) -> None:
        """Stops the job. A job that has already ended is left as it ended, without an error."""
        mqt_job = self._jobs.find(job)
        try:
            await asyncio.to_thread(mqt_job.cancel)
        except _MQT_ERRORS as refusal:
            # MQT refuses to cancel a job that has already ended. The job may
            # have ended only a moment ago, so we ask how it is only now.
            status = await _status_of(job, mqt_job)
            if status in _ENDED:
                logger.info("Job %s on %s had already ended %s", job.vendor_job_id, job.device_id, status.name)
                return
            raise IntegrationError(f"{_job_name(job)} could not be cancelled: {refusal}") from refusal

        logger.info("Cancelled job %s on %s", job.vendor_job_id, job.device_id)


def _job_name(job: JobRef) -> str:
    """How errors name a job, for example "Job 42 on mqt.ddsim.default"."""
    return f"Job {job.vendor_job_id} on {job.device_id}"


def _device_name(device_id: str) -> str:
    """How errors name a device, for example "QDMI device 'mqt.ddsim.default'"."""
    return f"QDMI device {device_id!r}"


def _why_there_is_no_result(status: qdmi.Job.Status) -> str:
    if status == qdmi.Job.Status.FAILED:
        return "failed"
    if status == qdmi.Job.Status.CANCELED:
        return "was cancelled"
    return "is not done yet"


async def _status_of(job: JobRef, mqt_job: qdmi.Job) -> qdmi.Job.Status:
    return await _call_mqt_translating_errors(job, mqt_job.check, "could not be checked")


@contextmanager
def _mqt_errors_reported_as(what_failed: str) -> Generator[None]:
    """Turns an error MQT raises inside the block into an ``IntegrationError``.

    The message says what failed and keeps MQT's reason, for example
    "QDMI device 'x' could not be described: Querying device property: Timeout.".
    Every call to MQT goes through here, so MQT's errors never reach the host.
    """
    try:
        yield
    except _MQT_ERRORS as error:
        raise IntegrationError(f"{what_failed}: {error}") from error


async def _call_mqt_translating_errors[Answer](job: JobRef, call: Callable[[], Answer], failure: str) -> Answer:
    """Runs a blocking MQT call about a job in a worker thread.

    If MQT raises, the host gets an ``IntegrationError`` instead, for example
    "Job 42 on mqt.ddsim.default could not be checked: Timeout.".
    """
    with _mqt_errors_reported_as(f"{_job_name(job)} {failure}"):
        return await asyncio.to_thread(call)


class InstalledDevices:
    """The QDMI devices installed with MQT Core, opened through its driver.

    Every method blocks while MQT opens a device: call them in a worker thread.
    """

    def __init__(self, driver: QDMIDriver) -> None:
        self._driver = driver

    def describe(self, device_id: str) -> DeviceInfo:
        device = self._open(device_id)
        with _mqt_errors_reported_as(f"{_device_name(device_id)} could not be described"):
            return DeviceInfo(
                id=device_id,
                name=device.name(),
                num_qubits=device.qubits_num(),
                runnable=_can_run_jobs(device),
            )

    def describe_all(self) -> list[DeviceInfo]:
        """Opens every installed device, one at a time. One that won't open or can't be described is left out."""
        devices = []
        for device_id in self._driver.registered_device_ids():
            try:
                devices.append(self.describe(device_id))
            except IntegrationError as error:
                # One broken device mustn't hide the others, but someone should hear about it.
                logger.warning("Left QDMI device %s out of the list: %s", device_id, error, exc_info=True)
        return devices

    def submit(self, device_id: str, program: str, shots: int) -> qdmi.Job:
        device = self._open(device_id)
        # We check this first, because MQT's refusal doesn't say why
        # ("Creating job: Permission denied." on 4.3).
        with _mqt_errors_reported_as(f"{_device_name(device_id)} could not be described"):
            runnable = _can_run_jobs(device)
        if not runnable:
            raise IntegrationError(f"{_device_name(device_id)} only describes a chip: it can't run jobs.")
        with _mqt_errors_reported_as(f"{_device_name(device_id)} did not accept the job"):
            return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)

    def _open(self, device_id: str) -> QDMIDevice:
        """``ResourceNotFound`` if the device isn't installed, ``IntegrationError`` if it won't open."""
        # We check the installed list first, so we never have to read MQT's error text.
        if device_id not in self._driver.registered_device_ids():
            raise ResourceNotFound(f"No {_device_name(device_id)}.")
        with _mqt_errors_reported_as(f"{_device_name(device_id)} could not be opened"):
            return self._driver.open_device(device_id)


def _can_run_jobs(device: QDMIDevice) -> bool:
    # Our submit always sends OpenQASM 3. A device without it only describes a chip.
    return qdmi.ProgramFormat.QASM3 in device.supported_program_formats()


class InMemoryJobRegistry:
    """MQT's handles for the jobs this integration submitted, so we can check on them later.

    A job is kept under its device and its job id together, because two
    devices can hand out the same job id. Nothing here survives a restart.
    """

    def __init__(self) -> None:
        self._mqt_jobs: dict[tuple[str, str], qdmi.Job] = {}

    def keep(self, job: JobRef, mqt_job: qdmi.Job) -> None:
        self._mqt_jobs[(job.device_id, job.vendor_job_id)] = mqt_job

    def find(self, job: JobRef) -> qdmi.Job:
        try:
            return self._mqt_jobs[(job.device_id, job.vendor_job_id)]
        except KeyError:
            raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}.") from None
