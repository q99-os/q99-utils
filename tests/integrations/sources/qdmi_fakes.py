"""Stand-ins for MQT Core's QDMI driver, devices and jobs, for the QDMI tests."""

from unittest.mock import AsyncMock

from q99_utils.enums import SourceEnum
from q99_utils.integrations.sources.qdmi import QDMIDriver, QDMIIntegration


class FakeJob:
    """Stands in for MQT's qdmi.Job: an id and counts we choose."""

    def __init__(self, job_id: str, counts: dict[str, int]) -> None:
        self.id = job_id
        self._counts = counts

    def get_counts(self) -> dict[str, int]:
        return self._counts


class FakeDevice:
    """Stands in for an opened MQT device that accepts the job."""

    def __init__(self, job: FakeJob) -> None:
        self._job = job

    def submit_job(self, program: str, program_format: object, num_shots: int) -> FakeJob:
        return self._job


class RefusingDevice:
    """Stands in for an opened MQT device that refuses the job, the way MQT reports it."""

    def __init__(self, error: Exception) -> None:
        self._error = error

    def submit_job(self, program: str, program_format: object, num_shots: int) -> FakeJob:
        raise self._error


class FakeDriver:
    """Stands in for MQT's builtin_driver: the devices we give it, by id."""

    def __init__(self, devices: dict[str, FakeDevice | RefusingDevice]) -> None:
        self._devices = devices
        self.opened: list[str] = []

    def registered_device_ids(self) -> list[str]:
        return list(self._devices)

    def open_device(self, device_id: str) -> FakeDevice | RefusingDevice:
        self.opened.append(device_id)
        return self._devices[device_id]


def qpu_with(driver: QDMIDriver) -> QDMIIntegration:
    """An integration that finds and opens devices through the given fake instead of MQT."""
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=driver)
