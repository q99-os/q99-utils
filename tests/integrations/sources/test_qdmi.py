"""QDMI: quantum computers and simulators reached through MQT Core's QDMI driver."""

import asyncio
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.core.qpu import JobRef, JobStatus, QPUIntegration
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.qdmi import DeviceOpener, QDMIIntegration

SIMULATOR = "mqt.ddsim.default"

BELL = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""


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


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


def qpu_opening(open_device: DeviceOpener) -> QDMIIntegration:
    """An integration that opens devices with the given fake instead of MQT."""
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), open_device=open_device)


async def wait_until_done(qpu, job, timeout_s=30.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while (status := await qpu.get_status(job)) is not JobStatus.DONE:
        assert asyncio.get_running_loop().time() < deadline, f"job still {status} after {timeout_s} s"
        await asyncio.sleep(0.05)


def test_qdmi_is_a_registered_integration():
    assert get_integration_class(SourceEnum.qdmi) is QDMIIntegration


def test_the_integrations_import_without_the_quantum_extra():
    # A fresh interpreter: the registry is process-wide state.
    without_mqt = (
        "import logging, sys; logging.basicConfig(); sys.modules['mqt'] = None\n"
        "from q99_utils.enums import SourceEnum\n"
        "from q99_utils.integrations import get_integration_class\n"
        "assert get_integration_class(SourceEnum.qdmi) is None\n"
    )
    run = subprocess.run([sys.executable, "-c", without_mqt], capture_output=True, text=True)

    assert run.returncode == 0, run.stderr
    assert "install q99-utils[quantum]" in run.stderr


def test_qdmi_is_a_quantum_computer_integration(qpu):
    assert isinstance(qpu, QPUIntegration)


async def test_a_bell_circuit_runs_on_the_simulator(qpu):
    job = await qpu.submit(SIMULATOR, BELL, shots=1000)
    await wait_until_done(qpu, job)

    result = await qpu.get_result(job)

    assert set(result.counts) <= {"00", "11"}
    assert sum(result.counts.values()) == 1000


async def test_a_job_without_shots_is_refused_before_it_reaches_the_device():
    opened = []
    qpu = qpu_opening(opened.append)

    with pytest.raises(ValueError):
        await qpu.submit(SIMULATOR, BELL, shots=0)

    assert opened == []


async def test_an_unknown_job_is_not_found(qpu):
    stranger = JobRef(device_id=SIMULATOR, vendor_job_id="never-submitted", shots=10)

    with pytest.raises(ResourceNotFound):
        await qpu.get_status(stranger)


async def test_an_unknown_device_is_an_integration_error(qpu):
    with pytest.raises(IntegrationError, match="no.such.device"):
        await qpu.submit("no.such.device", BELL, shots=10)


async def test_two_devices_can_use_the_same_job_id():
    devices = {
        "device.a": FakeDevice(FakeJob("7", {"00": 10})),
        "device.b": FakeDevice(FakeJob("7", {"11": 10})),
    }
    qpu = qpu_opening(lambda device_id: devices[device_id])

    on_a = await qpu.submit("device.a", BELL, shots=10)
    on_b = await qpu.submit("device.b", BELL, shots=10)

    assert (await qpu.get_result(on_a)).counts == {"00": 10}
    assert (await qpu.get_result(on_b)).counts == {"11": 10}


async def test_a_job_asked_for_on_another_device_is_not_found():
    qpu = qpu_opening(lambda device_id: FakeDevice(FakeJob("7", {"00": 10})))
    job = await qpu.submit("device.a", BELL, shots=10)

    on_another_device = job.model_copy(update={"device_id": "device.b"})

    with pytest.raises(ResourceNotFound):
        await qpu.get_status(on_another_device)


@pytest.mark.parametrize(
    "refusal",
    [
        RuntimeError("Submitting job: Permission denied."),
        ValueError("Submitting job: Invalid argument."),
    ],
)
async def test_a_device_that_refuses_the_job_is_an_integration_error(refusal):
    qpu = qpu_opening(lambda device_id: RefusingDevice(refusal))

    with pytest.raises(IntegrationError, match=str(refusal)) as refused:
        await qpu.submit(SIMULATOR, BELL, shots=10)

    assert SIMULATOR in str(refused.value)
