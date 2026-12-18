"""Stand-ins for MQT Core's QDMI driver, devices and jobs, for the QDMI tests.

They answer with MQT's own types (``qdmi.Job.Status``, ``qdmi.ProgramFormat``) on
purpose: they replace MQT, so they must look like MQT to ``qdmi.py``, the only
module that translates MQT's types into ours.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.sources.qdmi import QDMIDriver, QDMIIntegration


class FakeJob:
    """Stands in for MQT's qdmi.Job: an id and counts we choose."""

    def __init__(self, job_id: str, counts: dict[str, int]) -> None:
        self.id = job_id
        self._counts = counts

    def check(self) -> qdmi.Job.Status:
        # MQT's status, not our JobStatus: get_status must do the translating.
        return qdmi.Job.Status.DONE

    def get_counts(self) -> dict[str, int]:
        return self._counts


class FakeDevice:
    """Stands in for an opened MQT device that accepts the job."""

    def __init__(
        self,
        job: FakeJob | None = None,
        *,
        name: str = "Fake device",
        num_qubits: int = 2,
        formats: tuple[qdmi.ProgramFormat, ...] = (qdmi.ProgramFormat.QASM3,),
    ) -> None:
        self._job = job
        self._name = name
        self._num_qubits = num_qubits
        self._formats = formats

    def open(self) -> FakeDevice:
        """What FakeDriver.open_device hands back for this device."""
        return self

    def name(self) -> str:
        return self._name

    def qubits_num(self) -> int:
        return self._num_qubits

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return list(self._formats)

    def submit_job(self, program: str, program_format: object, num_shots: int) -> FakeJob:
        assert self._job is not None, "give the FakeDevice a job to hand back"
        return self._job


class RefusingDevice(FakeDevice):
    """Stands in for an opened MQT device that refuses the job, the way MQT reports it."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def submit_job(self, program: str, program_format: object, num_shots: int) -> FakeJob:
        raise self._error


class UnopenableDevice(FakeDevice):
    """Stands in for an installed MQT device that fails when it's opened, the way MQT reports it."""

    def __init__(self, error: Exception) -> None:
        super().__init__()
        self._error = error

    def open(self) -> FakeDevice:
        raise self._error


class FakeDriver:
    """Stands in for MQT's builtin_driver: the devices we give it, by id."""

    def __init__(self, devices: dict[str, FakeDevice]) -> None:
        self._devices = devices
        self.opened: list[str] = []

    def registered_device_ids(self) -> list[str]:
        return list(self._devices)

    def open_device(self, device_id: str) -> FakeDevice:
        self.opened.append(device_id)
        return self._devices[device_id].open()


def qpu_with(driver: QDMIDriver) -> QDMIIntegration:
    """An integration that finds and opens devices through the given fake instead of MQT."""
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=driver)
