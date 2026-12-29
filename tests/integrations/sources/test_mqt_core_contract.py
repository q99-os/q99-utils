"""What q99_utils/integrations/sources/qdmi.py relies on MQT Core to do.

These tests check MQT, not our code. Each one pins one thing qdmi.py relies
on, and its name says what that is, so a failure after an MQT upgrade reads as
"this changed". They run against the real mqt-core and the devices it ships
with: offline, fast and free.

They only fail when something we use goes missing or behaves differently,
never because MQT adds something: no test compares MQT's whole API, and none
asks for an exact list of devices or formats. (Res-Dev experiment 19 recorded
MQT 4.2.1's whole API in ``qdmi_api_4.2.1.json``; it's a reference, not a test.)

When one fails after an upgrade, read what changed in MQT, fix qdmi.py, and
update the test and QUANTUM.md together.
"""

import gc
import threading
import time
from collections.abc import Callable
from contextlib import suppress

import pytest
from mqt.core import qdmi

from q99_utils.integrations.core.qpu import JobStatus
from q99_utils.integrations.sources.qdmi import _MQT_ERRORS

SIMULATOR = "mqt.ddsim.default"

ONE_QUBIT = 'OPENQASM 3.0; include "stdgates.inc"; qubit[1] q; bit[1] c; c = measure q;'
MALFORMED = "this is not OpenQASM"
# Entangles 24 qubits, so DDSIM takes about 6 s on it, and a cancel stops it at
# once. (With only H gates the qubits stay independent and DDSIM is done in a
# few milliseconds, before a test can cancel it.)
SLOW = (
    'OPENQASM 3.0; include "stdgates.inc"; qubit[24] q; bit[24] c; '
    + " ".join(f"h q[{i}]; cx q[{i}], q[{(i + 1) % 24}];" for i in range(24)) * 30
    + " c = measure q;"
)


@pytest.fixture
def driver():
    # Read when each test runs, not at import, so each test reaches MQT's
    # driver as qdmi.py's default does.
    return qdmi.builtin_driver


@pytest.fixture
def simulator(driver):
    return driver.open_device(SIMULATOR)


def chip_only_device_ids() -> list[str]:
    return [device_id for device_id in qdmi.builtin_driver.registered_device_ids() if device_id.startswith("mqt.sc.")]


def submit(device, program: str = ONE_QUBIT, shots: int = 10) -> qdmi.Job:
    return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)


def wait_until_it_ends(job: qdmi.Job, timeout_s: float = 30.0) -> qdmi.Job.Status:
    deadline = time.monotonic() + timeout_s
    ended = {qdmi.Job.Status.DONE, qdmi.Job.Status.FAILED, qdmi.Job.Status.CANCELED}
    while (status := job.check()) not in ended:
        assert time.monotonic() < deadline, f"job still {status} after {timeout_s} s"
        time.sleep(0.01)
    return status


def a_done_job(device) -> qdmi.Job:
    job = submit(device)
    assert wait_until_it_ends(job) == qdmi.Job.Status.DONE
    return job


def a_failed_job(device) -> qdmi.Job:
    job = submit(device, MALFORMED)
    assert wait_until_it_ends(job) == qdmi.Job.Status.FAILED
    return job


def a_running_job(device, timeout_s: float = 5.0) -> qdmi.Job:
    job = submit(device, SLOW, shots=1000)
    deadline = time.monotonic() + timeout_s
    while (status := job.check()) != qdmi.Job.Status.RUNNING:
        assert time.monotonic() < deadline, f"job still {status} after {timeout_s} s"
        time.sleep(0.01)
    return job


def a_cancelled_job(device) -> qdmi.Job:
    job = submit(device, SLOW, shots=1000)
    job.cancel()
    assert job.check() == qdmi.Job.Status.CANCELED
    return job


# --- The driver: listing and opening devices -----------------------------------


def test_the_driver_lists_installed_device_ids_as_strings(driver):
    device_ids = driver.registered_device_ids()

    assert all(isinstance(device_id, str) for device_id in device_ids)
    assert SIMULATOR in device_ids


def test_the_driver_opens_an_installed_device_by_its_id(driver):
    device = driver.open_device(SIMULATOR)

    assert isinstance(device, qdmi.Device)


# --- A device: what it is, and taking a job -------------------------------------


def test_a_device_tells_its_name_and_number_of_qubits(simulator):
    assert isinstance(simulator.name(), str)
    assert isinstance(simulator.qubits_num(), int)


def test_a_device_lists_the_program_formats_it_takes_and_the_simulator_takes_openqasm_3(simulator):
    # qdmi.py calls a device runnable when this list has QASM3.
    formats = simulator.supported_program_formats()

    assert all(isinstance(program_format, qdmi.ProgramFormat) for program_format in formats)
    assert qdmi.ProgramFormat.QASM3 in formats


@pytest.mark.parametrize("device_id", chip_only_device_ids())
def test_the_chip_only_devices_accept_no_program_formats(driver, device_id):
    # So qdmi.py reports them as not runnable, and refuses a submit before MQT does.
    assert driver.open_device(device_id).supported_program_formats() == []


def test_a_device_takes_an_openqasm_3_program_and_hands_back_a_job_with_an_id(simulator):
    job = submit(simulator)

    assert isinstance(job, qdmi.Job)
    assert str(job.id)


# --- A job: status, counts, cancel ----------------------------------------------


def submit_and_keep_only_the_job(driver, program: str = ONE_QUBIT, shots: int = 10) -> qdmi.Job:
    """Like qdmi.py's submit: opens the device just for this job, and lets it go."""
    return submit(driver.open_device(SIMULATOR), program, shots)


def in_another_thread[Answer](call: Callable[[], Answer]) -> Answer:
    """Runs ``call`` in a new thread and hands back what it returned or raised."""
    outcome: list = []

    def run() -> None:
        try:
            outcome.append((True, call()))
        except BaseException as error:  # handed back to the caller below
            outcome.append((False, error))

    thread = threading.Thread(target=run)
    thread.start()
    thread.join()
    [(answered, answer)] = outcome
    if not answered:
        raise answer
    return answer


def test_jobs_submitted_to_the_same_device_get_different_ids(driver):
    # InMemoryJobRegistry keeps each job under its device and its id. Two jobs
    # with one id on one device would mean the second hides the first.
    job_ids = [str(submit_and_keep_only_the_job(driver).id) for _ in range(20)]

    assert len(set(job_ids)) == len(job_ids), f"repeated job ids: {sorted(job_ids)}"


def test_a_job_keeps_working_after_its_device_is_let_go(driver):
    # qdmi.py opens a device for each call and keeps only the job.
    job = submit_and_keep_only_the_job(driver)
    gc.collect()

    assert wait_until_it_ends(job) == qdmi.Job.Status.DONE
    assert sum(job.get_counts().values()) == 10


def test_a_job_answers_from_threads_other_than_the_one_that_submitted_it(driver):
    # qdmi.py runs every MQT call in a worker thread (asyncio.to_thread), so
    # the thread that checks a job is rarely the one that submitted it.
    finished = in_another_thread(lambda: submit_and_keep_only_the_job(driver))
    running = in_another_thread(lambda: a_running_job(driver.open_device(SIMULATOR)))

    in_another_thread(running.cancel)
    assert in_another_thread(running.check) == qdmi.Job.Status.CANCELED
    assert in_another_thread(lambda: wait_until_it_ends(finished)) == qdmi.Job.Status.DONE
    assert sum(in_another_thread(finished.get_counts).values()) == 10


def test_a_job_has_exactly_the_seven_states_the_host_knows():
    # qdmi.py turns MQT's status into ours by name. A state added or renamed in
    # MQT would reach the host as a crash, so here an exact match is what we use.
    assert {status.name for status in qdmi.Job.Status} == {status.value for status in JobStatus}


def test_checking_a_job_answers_with_one_of_those_states(simulator):
    status = submit(simulator).check()

    assert isinstance(status, qdmi.Job.Status), f"check() now answers {status!r}"


def test_a_done_job_hands_back_its_counts_by_bitstring(simulator):
    counts = a_done_job(simulator).get_counts()

    assert all(isinstance(bitstring, str) and isinstance(times, int) for bitstring, times in counts.items())
    assert sum(counts.values()) == 10


def test_a_malformed_program_is_accepted_and_the_job_ends_failed(simulator):
    # qdmi.py doesn't check programs: the host learns about a bad one from the status.
    assert wait_until_it_ends(submit(simulator, MALFORMED)) == qdmi.Job.Status.FAILED


def test_asking_a_running_job_for_its_counts_raises(simulator):
    # Not empty counts, which the host could take for a real result.
    job = a_running_job(simulator)

    with pytest.raises(_MQT_ERRORS):
        job.get_counts()

    job.cancel()


@pytest.mark.parametrize("ended_job", [a_failed_job, a_cancelled_job], ids=["failed", "cancelled"])
def test_asking_a_job_that_ended_without_finishing_for_its_counts_raises(simulator, ended_job):
    with pytest.raises(_MQT_ERRORS):
        ended_job(simulator).get_counts()


def test_a_running_job_can_be_cancelled(simulator):
    job = a_running_job(simulator)

    job.cancel()

    assert job.check() == qdmi.Job.Status.CANCELED


@pytest.mark.parametrize("ended_job", [a_done_job, a_failed_job, a_cancelled_job], ids=["done", "failed", "cancelled"])
def test_cancelling_a_job_that_has_ended_leaves_it_as_it_ended(simulator, ended_job):
    # qdmi.py's cancel catches MQT's refusal, then asks how the job ended. On
    # 4.2.1 a done or failed job refuses with ValueError and a cancelled one
    # raises nothing: either is fine, as long as the job keeps its ending.
    # That the refusal is one qdmi.py translates is checked further down.
    job = ended_job(simulator)
    how_it_ended = job.check()

    with suppress(*_MQT_ERRORS):
        job.cancel()

    assert job.check() == how_it_ended


def test_ddsim_cannot_find_a_job_by_its_id(simulator):
    # So qdmi.py keeps each job's handle in memory (InMemoryJobRegistry). When
    # this fails, a device can find its jobs again: see SCRUM-936.
    job = submit(simulator)

    with pytest.raises(RuntimeError, match="Not supported"):
        simulator.retrieve_job_by_id(str(job.id))


# --- How MQT refuses ------------------------------------------------------------


@pytest.mark.parametrize(
    "refused_call",
    [
        pytest.param(lambda driver: driver.open_device("no.such.device"), id="open an unknown device"),
        pytest.param(lambda driver: submit(driver.open_device("mqt.sc.iqm.garnet")), id="submit to a chip-only device"),
        pytest.param(lambda driver: a_done_job(driver.open_device(SIMULATOR)).cancel(), id="cancel a done job"),
        pytest.param(
            lambda driver: a_failed_job(driver.open_device(SIMULATOR)).get_counts(), id="counts of a failed job"
        ),
        pytest.param(
            lambda driver: driver.open_device(SIMULATOR).retrieve_job_by_id("42"), id="find a job by its id"
        ),
    ],
)
def test_mqt_refuses_only_with_the_errors_qdmi_py_translates(driver, refused_call):
    # qdmi.py turns exactly _MQT_ERRORS into IntegrationError. Any other error
    # type would reach the host raw.
    with pytest.raises(Exception) as refusal:
        refused_call(driver)

    assert isinstance(refusal.value, _MQT_ERRORS), f"MQT now refuses with {type(refusal.value).__name__}"
