"""QDMI: quantum computers and simulators reached through MQT Core's QDMI driver.

The tests use the real MQT Core and the devices it ships with: the DDSIM
simulator, which runs jobs, and the mqt.sc.* devices, which only describe a
chip and refuse jobs. A stub stands in only where MQT can't create the case.
"""

import asyncio
import logging
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.core.qpu import JobRef, JobStatus, QPUIntegration
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.qdmi import QDMIIntegration, SubmittedJobs

SIMULATOR = "mqt.ddsim.default"
# Describes an IQM chip, but can't run jobs.
CHIP_ONLY = "mqt.sc.iqm.garnet"

BELL = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""

# Big enough that DDSIM is still on it when the test cancels it.
SLOW = (
    'OPENQASM 3.0; include "stdgates.inc"; qubit[24] q; bit[24] c; '
    + " ".join(f"h q[{i}];" for i in range(24)) * 30
    + " c = measure q;"
)


class DeviceThatNumbersEveryJobOne:
    """A stub: every job it takes gets id "1" and the counts given.

    DDSIM's job ids are random, so only a stub can make two devices hand out
    the same id.
    """

    def __init__(self, counts: dict[str, int]) -> None:
        self._counts = counts

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> SimpleNamespace:
        return SimpleNamespace(id="1", get_counts=lambda: self._counts)


class DeviceThatRefusesWith:
    """A stub: refuses every job with the error given.

    MQT refuses with RuntimeError, or with ValueError for "invalid argument" and
    IndexError for "out of range". No installed device refuses an OpenQASM 3 job
    from us: DDSIM takes it, and the chip-only devices are stopped before MQT.
    """

    def __init__(self, error: Exception) -> None:
        self._error = error

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> SimpleNamespace:
        raise self._error


class DeviceThatLooksUpItsJobs:
    """A stub: keeps every job it takes, and finds it again by id.

    MQT has ``retrieve_job_by_id`` for this. DDSIM doesn't support it; Braket's
    and IBM's devices do.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, SimpleNamespace] = {}

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> SimpleNamespace:
        job = SimpleNamespace(id=str(len(self._jobs) + 1), check=lambda: qdmi.Job.Status.QUEUED)
        self._jobs[job.id] = job
        return job

    def retrieve_job_by_id(self, job_id: str) -> SimpleNamespace:
        return self._jobs[job_id]


StubDevice = DeviceThatNumbersEveryJobOne | DeviceThatRefusesWith | DeviceThatLooksUpItsJobs


class StubDriver:
    """A stub for MQT's driver: the devices given are the installed ones."""

    def __init__(self, devices: dict[str, StubDevice]) -> None:
        self._devices = devices

    def registered_device_ids(self) -> list[str]:
        return list(self._devices)

    def open_device(self, device_id: str, *, token: str | None = None) -> StubDevice:
        return self._devices[device_id]


class VendorThatShowsJobsOnlyToTheirOwner:
    """A stub for a paid vendor's driver, with one device, ``vendor.qpu``.

    A device opened with a token sees only the jobs submitted with that token,
    the way IBM's and Braket's tie jobs to an account. No paid vendor runs
    locally, so this can't be checked against a real one yet.
    """

    def __init__(self) -> None:
        self._jobs: dict[str, tuple[str | None, SimpleNamespace]] = {}

    def registered_device_ids(self) -> list[str]:
        return ["vendor.qpu"]

    def open_device(self, device_id: str, *, token: str | None = None) -> "VendorDeviceSession":
        return VendorDeviceSession(self._jobs, token)


class VendorDeviceSession:
    def __init__(self, jobs: dict[str, tuple[str | None, SimpleNamespace]], token: str | None) -> None:
        self._jobs = jobs
        self._token = token

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> SimpleNamespace:
        job = SimpleNamespace(id=str(len(self._jobs) + 1), check=lambda: qdmi.Job.Status.QUEUED)
        self._jobs[job.id] = (self._token, job)
        return job

    def retrieve_job_by_id(self, job_id: str) -> SimpleNamespace:
        owner, job = self._jobs[job_id]
        if owner != self._token:
            raise RuntimeError("Retrieving job: Permission denied.")
        return job


def user_manager_that_returns(credential: dict[str, str]) -> AsyncMock:
    um_sdk = AsyncMock()
    um_sdk.get_credential.return_value = credential
    return um_sdk


def qpu_of_a_company(driver: VendorThatShowsJobsOnlyToTheirOwner, api_key: str) -> QDMIIntegration:
    """An integration that acts for one company, whose credential holds ``api_key``."""
    um_sdk = user_manager_that_returns({"source": SourceEnum.qdmi, "api_key": api_key})
    qpu = QDMIIntegration(source=SourceEnum.qdmi, um_sdk=um_sdk, driver=driver, submitted_jobs=SubmittedJobs())
    qpu.credential_id = f"credential-with-{api_key}"
    return qpu


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


def qpu_with(driver: StubDriver) -> QDMIIntegration:
    """An integration that lists and opens devices through the stub instead of MQT."""
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=driver)


async def wait_until(qpu, job, expected: JobStatus, timeout_s=30.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while (status := await qpu.get_status(job)) is not expected:
        assert asyncio.get_running_loop().time() < deadline, f"job still {status} after {timeout_s} s"
        await asyncio.sleep(0.05)


def our_log_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name.startswith("q99_utils")]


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
    await wait_until(qpu, job, JobStatus.DONE)

    result = await qpu.get_result(job)

    assert set(result.counts) <= {"00", "11"}
    assert sum(result.counts.values()) == 1000


async def test_a_malformed_program_is_accepted_and_ends_failed(qpu):
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)

    await wait_until(qpu, job, JobStatus.FAILED)


async def test_the_result_of_a_failed_job_says_it_failed(qpu):
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)
    await wait_until(qpu, job, JobStatus.FAILED)

    with pytest.raises(IntegrationError, match=f"Job {job.vendor_job_id} on {SIMULATOR} failed"):
        await qpu.get_result(job)


async def test_a_cancelled_job_ends_cancelled(qpu):
    job = await qpu.submit(SIMULATOR, SLOW, shots=1000)

    await qpu.cancel(job)

    assert await qpu.get_status(job) is JobStatus.CANCELED


async def test_cancelling_a_finished_job_leaves_it_finished(qpu):
    job = await qpu.submit(SIMULATOR, BELL, shots=10)
    await wait_until(qpu, job, JobStatus.DONE)

    await qpu.cancel(job)

    assert await qpu.get_status(job) is JobStatus.DONE


async def test_cancelling_a_failed_job_leaves_it_failed(qpu):
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)
    await wait_until(qpu, job, JobStatus.FAILED)

    await qpu.cancel(job)

    assert await qpu.get_status(job) is JobStatus.FAILED


async def test_the_result_of_a_cancelled_job_says_it_was_cancelled(qpu):
    job = await qpu.submit(SIMULATOR, SLOW, shots=1000)
    await qpu.cancel(job)

    with pytest.raises(IntegrationError, match=f"Job {job.vendor_job_id} on {SIMULATOR} was cancelled"):
        await qpu.get_result(job)


async def test_the_result_of_a_job_that_is_not_done_says_so(qpu):
    job = await qpu.submit(SIMULATOR, SLOW, shots=1000)

    with pytest.raises(IntegrationError, match=f"Job {job.vendor_job_id} on {SIMULATOR} is not done yet"):
        await qpu.get_result(job)

    await qpu.cancel(job)


async def test_a_job_can_be_followed_from_another_instance(qpu):
    # The engine builds a new integration for every call.
    job = await qpu.submit(SIMULATOR, BELL, shots=1000)
    another = QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())

    await wait_until(another, job, JobStatus.DONE)

    assert sum((await another.get_result(job)).counts.values()) == 1000


async def test_a_job_cannot_be_followed_with_another_credential():
    # The simulator takes no token, so the credentials hold none.
    owner = QDMIIntegration(source=SourceEnum.qdmi, um_sdk=user_manager_that_returns({"source": SourceEnum.qdmi}))
    owner.credential_id = "credential-of-company-a"
    job = await owner.submit(SIMULATOR, BELL, shots=10)

    stranger = QDMIIntegration(source=SourceEnum.qdmi, um_sdk=user_manager_that_returns({"source": SourceEnum.qdmi}))
    stranger.credential_id = "credential-of-company-b"

    with pytest.raises(ResourceNotFound):
        await stranger.get_status(job)


async def test_after_a_restart_a_job_is_looked_up_on_its_device():
    driver = StubDriver({"device.a": DeviceThatLooksUpItsJobs()})
    before_the_restart = QDMIIntegration(
        source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=driver, submitted_jobs=SubmittedJobs()
    )
    job = await before_the_restart.submit("device.a", BELL, shots=10)

    # A new process remembers no job handles.
    after_the_restart = QDMIIntegration(
        source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=driver, submitted_jobs=SubmittedJobs()
    )

    assert await after_the_restart.get_status(job) is JobStatus.QUEUED


async def test_on_a_paid_device_a_company_follows_its_own_job_from_a_new_integration():
    vendor = VendorThatShowsJobsOnlyToTheirOwner()
    job = await qpu_of_a_company(vendor, api_key="token-of-company-a").submit("vendor.qpu", BELL, shots=10)

    # The engine builds a new integration for every call; it remembers no job.
    later = qpu_of_a_company(vendor, api_key="token-of-company-a")

    assert await later.get_status(job) is JobStatus.QUEUED


async def test_on_a_paid_device_a_company_cannot_read_another_companys_job():
    vendor = VendorThatShowsJobsOnlyToTheirOwner()
    job = await qpu_of_a_company(vendor, api_key="token-of-company-a").submit("vendor.qpu", BELL, shots=10)

    company_b = qpu_of_a_company(vendor, api_key="token-of-company-b")

    with pytest.raises(ResourceNotFound):
        await company_b.get_status(job)


async def test_a_job_without_shots_is_refused_before_it_reaches_the_device():
    # No devices at all: only our own check can refuse it.
    qpu = qpu_with(StubDriver({}))

    with pytest.raises(ValueError):
        await qpu.submit(SIMULATOR, BELL, shots=0)


async def test_an_unknown_job_is_not_found(qpu):
    stranger = JobRef(device_id=SIMULATOR, vendor_job_id="never-submitted", shots=10)

    with pytest.raises(ResourceNotFound):
        await qpu.get_status(stranger)


async def test_submitting_to_an_unknown_device_is_not_found(qpu):
    with pytest.raises(ResourceNotFound, match="no.such.device"):
        await qpu.submit("no.such.device", BELL, shots=10)


async def test_two_devices_can_use_the_same_job_id():
    qpu = qpu_with(
        StubDriver(
            {
                "device.a": DeviceThatNumbersEveryJobOne({"00": 10}),
                "device.b": DeviceThatNumbersEveryJobOne({"11": 10}),
            }
        )
    )

    on_a = await qpu.submit("device.a", BELL, shots=10)
    on_b = await qpu.submit("device.b", BELL, shots=10)

    assert on_a.vendor_job_id == on_b.vendor_job_id
    assert (await qpu.get_result(on_a)).counts == {"00": 10}
    assert (await qpu.get_result(on_b)).counts == {"11": 10}


async def test_a_job_asked_for_on_another_device_is_not_found(qpu):
    job = await qpu.submit(SIMULATOR, BELL, shots=10)

    on_another_device = job.model_copy(update={"device_id": CHIP_ONLY})

    with pytest.raises(ResourceNotFound):
        await qpu.get_status(on_another_device)


async def test_submitting_to_a_device_that_only_describes_a_chip_says_it_cannot_run_jobs(qpu):
    with pytest.raises(IntegrationError, match=f"{CHIP_ONLY}.* can't run jobs"):
        await qpu.submit(CHIP_ONLY, BELL, shots=10)


@pytest.mark.parametrize(
    "refusal",
    [
        RuntimeError("Setting programs"),
        ValueError("Submitting job: Invalid argument."),
        IndexError("Submitting job: Out of range."),
    ],
)
async def test_every_kind_of_refusal_mqt_raises_is_an_integration_error(refusal):
    qpu = qpu_with(StubDriver({"device.a": DeviceThatRefusesWith(refusal)}))

    with pytest.raises(IntegrationError, match="device.a"):
        await qpu.submit("device.a", BELL, shots=10)


async def test_a_submitted_job_is_logged_without_its_program(qpu, caplog):
    with caplog.at_level(logging.INFO, logger="q99_utils"):
        job = await qpu.submit(SIMULATOR, BELL, shots=10)

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.INFO
    assert job.vendor_job_id in line.getMessage()
    assert SIMULATOR in line.getMessage()
    assert "10 shots" in line.getMessage()
    # A program can be a customer's work: never in the logs.
    assert "OPENQASM" not in caplog.text


async def test_reading_a_result_is_logged(qpu, caplog):
    job = await qpu.submit(SIMULATOR, BELL, shots=10)
    await wait_until(qpu, job, JobStatus.DONE)

    with caplog.at_level(logging.INFO, logger="q99_utils"):
        result = await qpu.get_result(job)

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.INFO
    assert job.vendor_job_id in line.getMessage()
    assert SIMULATOR in line.getMessage()
    assert f"{len(result.counts)} outcomes" in line.getMessage()


async def test_checking_a_status_logs_nothing(qpu, caplog):
    # Pollers check often: a line each time would drown the logs.
    job = await qpu.submit(SIMULATOR, BELL, shots=10)

    with caplog.at_level(logging.DEBUG, logger="q99_utils"):
        await qpu.get_status(job)

    assert our_log_lines(caplog) == []


@pytest.mark.parametrize("device_id", ["no.such.device", CHIP_ONLY])
async def test_a_submit_that_fails_logs_nothing(qpu, caplog, device_id):
    # The host gets the error and decides what to log.
    with caplog.at_level(logging.DEBUG, logger="q99_utils"), pytest.raises(IntegrationError):
        await qpu.submit(device_id, BELL, shots=10)

    assert our_log_lines(caplog) == []
