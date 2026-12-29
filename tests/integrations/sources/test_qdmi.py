"""QDMI: quantum computers and simulators reached through MQT Core's QDMI driver.

The tests use the real MQT Core and the devices it ships with: the DDSIM
simulator, which runs jobs, and the mqt.sc.* devices, which only describe a
chip and refuse jobs. A stand-in is used only where MQT can't create the case.
"""

import asyncio
import logging
import subprocess
import sys
from unittest.mock import AsyncMock, NonCallableMagicMock, create_autospec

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

# Entangles 24 qubits, so DDSIM takes about 6 s on it, and a cancel stops it at
# once. (With only H gates the qubits stay independent and DDSIM is done in a
# few milliseconds, before a test can cancel it.)
SLOW = (
    'OPENQASM 3.0; include "stdgates.inc"; qubit[24] q; bit[24] c; '
    + " ".join(f"h q[{i}]; cx q[{i}], q[{(i + 1) % 24}];" for i in range(24)) * 30
    + " c = measure q;"
)


# For the cases DDSIM can't create, the tests use stand-ins for MQT's jobs and
# devices. Each test says what the stand-in's calls do, right where you read it:
#
#     mqt_job = stand_in_mqt_job()
#     mqt_job.check.return_value = qdmi.Job.Status.DONE
#     mqt_job.get_counts.side_effect = RuntimeError("Getting counts: Out of memory.")
#
# They're built with autospec from MQT's own classes, so they only have the
# methods the real ones have: a misspelled or removed method fails the test.
# Their type is the mock's own, so a test can set what each call does.
# MQT's methods are compiled, so the arguments they get aren't checked.


def stand_in_mqt_job(job_id: str = "42") -> NonCallableMagicMock:
    mqt_job = create_autospec(qdmi.Job, instance=True)
    mqt_job.id = job_id
    return mqt_job


def stand_in_device_that_hands_out(mqt_job: NonCallableMagicMock) -> NonCallableMagicMock:
    """Takes every OpenQASM 3 job and hands back ``mqt_job``."""
    device = create_autospec(qdmi.Device, instance=True)
    device.supported_program_formats.return_value = [qdmi.ProgramFormat.QASM3]
    device.submit_job.return_value = mqt_job
    return device


class StubDriver:
    """A stub for MQT's driver: the devices given are the installed ones."""

    def __init__(self, devices: dict[str, qdmi.Device]) -> None:
        self._devices = devices

    def registered_device_ids(self) -> list[str]:
        return list(self._devices)

    def open_device(self, device_id: str) -> qdmi.Device:
        return self._devices[device_id]


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


def qpu_with(devices: dict[str, qdmi.Device]) -> QDMIIntegration:
    """An integration whose installed devices are the ones given, instead of MQT's."""
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=StubDriver(devices))


async def submit_to_a_stand_in_device(mqt_job: NonCallableMagicMock) -> tuple[QDMIIntegration, JobRef]:
    """Submits a job to a stand-in device that hands back ``mqt_job``. Returns the integration and the JobRef."""
    qpu = qpu_with({"stand.in.device": stand_in_device_that_hands_out(mqt_job)})
    job = await qpu.submit("stand.in.device", BELL, shots=10)
    return qpu, job


def name_of(job: JobRef) -> str:
    """How the integration's errors name a job."""
    return f"Job {job.vendor_job_id} on {job.device_id}"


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


def flip_only(qubit: int) -> str:
    """A 2-qubit program that flips one qubit and measures both."""
    return f'OPENQASM 3.0; include "stdgates.inc"; qubit[2] q; bit[2] c; x q[{qubit}]; c = measure q;'


@pytest.mark.parametrize(("flipped_qubit", "only_outcome"), [(0, "01"), (1, "10")])
async def test_results_use_qiskits_bit_order_where_the_rightmost_bit_is_qubit_0(qpu, flipped_qubit, only_outcome):
    # Braket and Cirq use the opposite order; their results are turned around
    # before they reach the host (SCRUM-858).
    job = await qpu.submit(SIMULATOR, flip_only(flipped_qubit), shots=100)
    await wait_until(qpu, job, JobStatus.DONE)

    result = await qpu.get_result(job)

    assert result.counts == {only_outcome: 100}


async def test_a_malformed_program_is_accepted_and_ends_failed(qpu):
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)

    await wait_until(qpu, job, JobStatus.FAILED)


async def test_the_result_of_a_failed_job_says_it_failed(qpu):
    job = await qpu.submit(SIMULATOR, "this is not OpenQASM", shots=10)
    await wait_until(qpu, job, JobStatus.FAILED)

    with pytest.raises(IntegrationError, match=f"{name_of(job)} failed"):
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

    with pytest.raises(IntegrationError, match=f"{name_of(job)} was cancelled"):
        await qpu.get_result(job)


async def test_the_result_of_a_job_that_is_not_done_says_so(qpu):
    job = await qpu.submit(SIMULATOR, SLOW, shots=1000)

    with pytest.raises(IntegrationError, match=f"{name_of(job)} is not done yet"):
        await qpu.get_result(job)

    await qpu.cancel(job)


async def test_a_job_without_shots_is_refused_before_it_reaches_the_device():
    # No devices at all: only our own check can refuse it.
    qpu = qpu_with({})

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
    # DDSIM's job ids are random, so only stand-ins can share one.
    mqt_job_on_a = stand_in_mqt_job("1")
    mqt_job_on_a.check.return_value = qdmi.Job.Status.DONE
    mqt_job_on_a.get_counts.return_value = {"00": 10}
    mqt_job_on_b = stand_in_mqt_job("1")
    mqt_job_on_b.check.return_value = qdmi.Job.Status.DONE
    mqt_job_on_b.get_counts.return_value = {"11": 10}
    qpu = qpu_with(
        {
            "device.a": stand_in_device_that_hands_out(mqt_job_on_a),
            "device.b": stand_in_device_that_hands_out(mqt_job_on_b),
        }
    )

    job_on_a = await qpu.submit("device.a", BELL, shots=10)
    job_on_b = await qpu.submit("device.b", BELL, shots=10)

    assert job_on_a.vendor_job_id == job_on_b.vendor_job_id
    assert (await qpu.get_result(job_on_a)).counts == {"00": 10}
    assert (await qpu.get_result(job_on_b)).counts == {"11": 10}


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
    # No installed device refuses an OpenQASM 3 job from us: DDSIM takes it,
    # and the chip-only devices are stopped before MQT.
    refusing_device = stand_in_device_that_hands_out(stand_in_mqt_job())
    refusing_device.submit_job.side_effect = refusal
    qpu = qpu_with({"refusing.device": refusing_device})

    with pytest.raises(IntegrationError, match="refusing.device"):
        await qpu.submit("refusing.device", BELL, shots=10)


async def test_submitting_to_a_device_that_cannot_say_what_it_runs_is_an_integration_error():
    # Before sending the job we ask the device which formats it takes, and
    # that question can time out too. DDSIM always answers.
    device = stand_in_device_that_hands_out(stand_in_mqt_job())
    device.supported_program_formats.side_effect = RuntimeError("Querying device property: Timeout.")
    qpu = qpu_with({"silent.device": device})

    with pytest.raises(IntegrationError, match="QDMI device 'silent.device' could not be described: .*Timeout"):
        await qpu.submit("silent.device", BELL, shots=10)


@pytest.mark.parametrize(
    "ask_about",
    [
        pytest.param(lambda qpu, job: qpu.get_status(job), id="status"),
        pytest.param(lambda qpu, job: qpu.get_result(job), id="result"),
        pytest.param(lambda qpu, job: qpu.cancel(job), id="cancel"),
    ],
)
async def test_a_vendor_that_stops_answering_about_a_job_is_an_integration_error(ask_about):
    # DDSIM runs in this process and always answers, so only a stand-in times out.
    mqt_job = stand_in_mqt_job()
    mqt_job.check.side_effect = RuntimeError("Checking job status: Timeout.")
    mqt_job.get_counts.side_effect = RuntimeError("Getting counts: Timeout.")
    mqt_job.cancel.side_effect = RuntimeError("Cancelling job: Timeout.")
    qpu, job = await submit_to_a_stand_in_device(mqt_job)

    with pytest.raises(IntegrationError, match=f"{name_of(job)} .*Timeout"):
        await ask_about(qpu, job)


async def test_cancelling_a_job_that_ends_while_being_cancelled_leaves_it_as_it_ended():
    # The job ends just before the cancel reaches it, and MQT refuses the
    # cancel as it does for any job that has ended (measured with DDSIM).
    # DDSIM can't be timed this finely.
    mqt_job = stand_in_mqt_job()
    mqt_job.cancel.side_effect = ValueError("Cancelling job: Invalid argument.")
    mqt_job.check.return_value = qdmi.Job.Status.DONE
    qpu, job = await submit_to_a_stand_in_device(mqt_job)

    await qpu.cancel(job)

    assert await qpu.get_status(job) is JobStatus.DONE


async def test_a_running_job_the_vendor_wont_cancel_says_so():
    mqt_job = stand_in_mqt_job()
    mqt_job.check.return_value = qdmi.Job.Status.RUNNING
    mqt_job.cancel.side_effect = RuntimeError("Cancelling job: Permission denied.")
    qpu, job = await submit_to_a_stand_in_device(mqt_job)

    with pytest.raises(IntegrationError, match=f"{name_of(job)} could not be cancelled: .*Permission denied"):
        await qpu.cancel(job)


async def test_a_done_job_whose_result_cannot_be_read_does_not_say_it_is_not_done():
    mqt_job = stand_in_mqt_job()
    mqt_job.check.return_value = qdmi.Job.Status.DONE
    mqt_job.get_counts.side_effect = RuntimeError("Getting counts: Out of memory.")
    qpu, job = await submit_to_a_stand_in_device(mqt_job)

    result_unreadable = f"{name_of(job)} is done, but its result could not be read: .*Out of memory"
    with pytest.raises(IntegrationError, match=result_unreadable):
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
