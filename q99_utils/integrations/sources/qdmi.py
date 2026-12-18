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
from q99_utils.um_sdk import UserManagerSDK


class QDMIJob(Protocol):
    """What the integration needs from a submitted job. MQT's jobs have it."""

    @property
    def id(self) -> str: ...

    def check(self) -> qdmi.Job.Status: ...

    def get_counts(self) -> dict[str, int]: ...


class QDMIDevice(Protocol):
    """What the integration needs from an opened device. MQT's devices have it."""

    def name(self) -> str: ...

    def qubits_num(self) -> int: ...

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]: ...

    def submit_job(self, program: str, program_format: qdmi.ProgramFormat, num_shots: int) -> QDMIJob: ...


class QDMIDriver(Protocol):
    """Finds and opens devices. MQT's ``qdmi.builtin_driver`` module is one."""

    def registered_device_ids(self) -> list[str]: ...

    def open_device(self, device_id: str) -> QDMIDevice: ...


# How MQT reports a device's refusal: RuntimeError, except "invalid argument"
# (ValueError) and "out of range" (IndexError).
_DEVICE_ERRORS = (RuntimeError, ValueError, IndexError)


@register(SourceEnum.qdmi)
class QDMIIntegration(QPUIntegration):
    def __init__(
        self,
        source: SourceEnum,
        um_sdk: UserManagerSDK,
        context: IntegrationContext | None = None,
        driver: QDMIDriver = qdmi.builtin_driver,
    ) -> None:
        """``driver`` finds and opens the devices. Tests pass a fake one.

        The default, MQT's ``builtin_driver``, opens only the device asked for.
        MQT also has ``qdmi.open_device``, but that one starts every installed
        device, and the Braket device then waits a long time looking for AWS
        credentials.
        """
        super().__init__(source=source, um_sdk=um_sdk, context=context)
        # Live job handles, by device and vendor job id: two devices can hand
        # out the same job id. They don't survive a restart.
        self._jobs: dict[tuple[str, str], QDMIJob] = {}
        self._driver = driver

    async def get_device(self, device_id: str) -> DeviceInfo:
        return await asyncio.to_thread(_describe, self._driver, device_id)

    async def submit(self, device_id: str, program: str, shots: int) -> JobRef:
        """Send an OpenQASM 3 program. Returns right away, before the program runs."""
        # JobRef checks shots too, but only after the job has reached the device.
        if shots <= 0:
            raise ValueError(f"shots must be positive, got {shots}")
        job = await asyncio.to_thread(_submit, self._driver, device_id, program, shots)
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

    def _job(self, job: JobRef) -> QDMIJob:
        try:
            return self._jobs[(job.device_id, job.vendor_job_id)]
        except KeyError:
            raise ResourceNotFound(f"No job {job.vendor_job_id} on {job.device_id}.") from None


def _open(driver: QDMIDriver, device_id: str) -> QDMIDevice:
    """The opened device. ``ResourceNotFound`` if it isn't installed, ``IntegrationError`` if it won't open."""
    # Checked against the installed devices, so we never have to read MQT's error text.
    if device_id not in driver.registered_device_ids():
        raise ResourceNotFound(f"No QDMI device {device_id!r}.")
    try:
        return driver.open_device(device_id)
    except _DEVICE_ERRORS as exc:
        raise IntegrationError(f"QDMI device {device_id!r} could not be opened: {exc}") from exc


def _describe(driver: QDMIDriver, device_id: str) -> DeviceInfo:
    device = _open(driver, device_id)
    return DeviceInfo(
        id=device_id,
        name=device.name(),
        num_qubits=device.qubits_num(),
        # Our submit always sends OpenQASM 3.
        runnable=qdmi.ProgramFormat.QASM3 in device.supported_program_formats(),
    )


def _submit(driver: QDMIDriver, device_id: str, program: str, shots: int) -> QDMIJob:
    device = _open(driver, device_id)
    try:
        return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)
    except _DEVICE_ERRORS as exc:
        raise IntegrationError(f"QDMI device {device_id!r} did not accept the job: {exc}") from exc
