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
from q99_utils.integrations.sources.qdmi import QDMIIntegration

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
    """A stub: every job it takes is done at once, with id "1" and the counts given.

    DDSIM's job ids are random, so only a stub can make two devices hand out
    the same id.
    """

    def __init__(self, counts: dict[str, int]) -> None:
        self._counts = counts

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> SimpleNamespace:
        return SimpleNamespace(id="1", check=lambda: qdmi.Job.Status.DONE, get_counts=lambda: self._counts)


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


class JobThatStopsAnswering:
    """A stub job whose every call fails the way MQT fails when the vendor times out.

    DDSIM runs in this process and always answers, so only a stub can time out.
    """

    id = "1"

    def check(self) -> qdmi.Job.Status:
        raise RuntimeError("Checking job status: Timeout.")

    def get_counts(self) -> dict[str, int]:
        raise RuntimeError("Getting counts: Timeout.")

    def cancel(self) -> None:
        raise RuntimeError("Cancelling job: Timeout.")


class JobThatEndsJustBeforeItIsCancelled:
    """A stub job that is running when first checked, and done by the time cancel reaches it.

    MQT then refuses the cancel as it does for any job that has ended (measured
    with DDSIM: ValueError "Invalid argument"). DDSIM can't be timed this finely.
    """

    id = "1"

    def __init__(self) -> None:
        self._status = qdmi.Job.Status.RUNNING

    def check(self) -> qdmi.Job.Status:
        status, self._status = self._status, qdmi.Job.Status.DONE
        return status

    def cancel(self) -> None:
        self._status = qdmi.Job.Status.DONE
        raise ValueError("Cancelling job: Invalid argument.")


class JobThatIsDoneButWhoseCountsCannotBeRead:
    """A stub job that is DONE, but whose counts MQT can't read (out of memory, say)."""

    id = "1"

    def check(self) -> qdmi.Job.Status:
        return qdmi.Job.Status.DONE

    def get_counts(self) -> dict[str, int]:
        raise RuntimeError("Getting counts: Out of memory.")


class RunningJobTheVendorWontCancel:
    """A stub job that keeps running, and whose vendor refuses to cancel it."""

    id = "1"

    def check(self) -> qdmi.Job.Status:
        return qdmi.Job.Status.RUNNING

    def cancel(self) -> None:
        raise RuntimeError("Cancelling job: Permission denied.")


StubJob = (
    JobThatStopsAnswering
    | JobThatEndsJustBeforeItIsCancelled
    | JobThatIsDoneButWhoseCountsCannotBeRead
    | RunningJobTheVendorWontCancel
)


class DeviceThatHandsOut:
    """A stub device: takes every job and hands back the stub job given."""

    def __init__(self, job: StubJob) -> None:
        self._job = job

    def supported_program_formats(self) -> list[qdmi.ProgramFormat]:
        return [qdmi.ProgramFormat.QASM3]

    def submit_job(self, program: str, program_format: object, num_shots: int) -> StubJob:
        return self._job


StubDevice = DeviceThatNumbersEveryJobOne | DeviceThatRefusesWith | DeviceThatHandsOut


class StubDriver:
    """A stub for MQT's driver: the devices given are the installed ones."""

    def __init__(self, devices: dict[str, StubDevice]) -> None:
        self._devices = devices

    def registered_device_ids(self) -> list[str]:
        return list(self._devices)

    def open_device(self, device_id: str) -> StubDevice:
        return self._devices[device_id]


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


@pytest.mark.parametrize("ask", ["get_status", "get_result", "cancel"])
async def test_a_vendor_that_stops_answering_about_a_job_is_an_integration_error(ask):
    qpu = qpu_with(StubDriver({"device.a": DeviceThatHandsOut(JobThatStopsAnswering())}))
    job = await qpu.submit("device.a", BELL, shots=10)

    with pytest.raises(IntegrationError, match="Job 1 on device.a.*Timeout"):
        await getattr(qpu, ask)(job)


async def test_cancelling_a_job_that_ends_while_being_cancelled_leaves_it_as_it_ended():
    qpu = qpu_with(StubDriver({"device.a": DeviceThatHandsOut(JobThatEndsJustBeforeItIsCancelled())}))
    job = await qpu.submit("device.a", BELL, shots=10)

    await qpu.cancel(job)

    assert await qpu.get_status(job) is JobStatus.DONE


async def test_a_running_job_the_vendor_wont_cancel_says_so():
    qpu = qpu_with(StubDriver({"device.a": DeviceThatHandsOut(RunningJobTheVendorWontCancel())}))
    job = await qpu.submit("device.a", BELL, shots=10)

    with pytest.raises(IntegrationError, match="Job 1 on device.a could not be cancelled.*Permission denied"):
        await qpu.cancel(job)


async def test_a_done_job_whose_result_cannot_be_read_does_not_say_it_is_not_done():
    qpu = qpu_with(StubDriver({"device.a": DeviceThatHandsOut(JobThatIsDoneButWhoseCountsCannotBeRead())}))
    job = await qpu.submit("device.a", BELL, shots=10)

    with pytest.raises(IntegrationError, match="Job 1 on device.a.*could not be read.*Out of memory"):
        await qpu.get_result(job)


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


async def test_cancelling_a_job_is_logged(qpu, caplog):
    job = await qpu.submit(SIMULATOR, SLOW, shots=10)

    with caplog.at_level(logging.INFO, logger="q99_utils"):
        await qpu.cancel(job)

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.INFO
    assert job.vendor_job_id in line.getMessage()
    assert SIMULATOR in line.getMessage()


async def test_cancelling_a_job_that_has_ended_is_logged_with_how_it_ended(qpu, caplog):
    job = await qpu.submit(SIMULATOR, BELL, shots=10)
    await wait_until(qpu, job, JobStatus.DONE)

    with caplog.at_level(logging.INFO, logger="q99_utils"):
        await qpu.cancel(job)

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.INFO
    assert job.vendor_job_id in line.getMessage()
    assert SIMULATOR in line.getMessage()
    assert "DONE" in line.getMessage()


async def test_a_failed_job_is_logged_as_a_warning_when_its_status_is_checked(qpu, caplog):
    # A job that fails is a problem someone may need to look into, not routine.
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)
    await wait_until(qpu, job, JobStatus.FAILED)
    caplog.clear()

    with caplog.at_level(logging.INFO, logger="q99_utils"):
        await qpu.get_status(job)

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.WARNING
    assert job.vendor_job_id in line.getMessage()
    assert SIMULATOR in line.getMessage()


@pytest.mark.parametrize("device_id", ["no.such.device", CHIP_ONLY])
async def test_a_submit_that_fails_logs_nothing(qpu, caplog, device_id):
    # The host gets the error and decides what to log.
    with caplog.at_level(logging.DEBUG, logger="q99_utils"), pytest.raises(IntegrationError):
        await qpu.submit(device_id, BELL, shots=10)

    assert our_log_lines(caplog) == []
