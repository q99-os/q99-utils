"""SCRUM-853 acceptance scenarios: failed and canceled jobs are reported clearly."""

import pytest

from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.quantum import JobStatus
from tests.quantum.helpers import BELL, wait_until_finished

pytest.importorskip("mqt.core.qdmi", reason="needs q99-utils[quantum]")

from q99_utils.quantum.qdmi import QDMIProvider  # noqa: E402

SIMULATOR = "mqt.ddsim.default"

# 22 qubits in superposition, 100 000 shots: runs long enough to be canceled.
LONG = (
    'OPENQASM 3.0;\ninclude "stdgates.inc";\nqubit[22] q;\nbit[22] c;\n'
    + "".join(f"h q[{i}];\n" for i in range(22))
    + "c = measure q;\n"
)


async def test_a_malformed_program():
    provider = QDMIProvider()

    # When I submit an invalid OpenQASM program
    job = await provider.submit(SIMULATOR, "OPENQASM 3.0; this is not qasm;", shots=10)

    # Then the job status becomes FAILED
    assert await wait_until_finished(provider, job) == JobStatus.FAILED

    # And asking for its result raises an error that says the job failed
    with pytest.raises(IntegrationError, match="failed"):
        await provider.get_result(job)


async def test_a_device_that_cannot_run_jobs():
    # When I submit to "mqt.sc.iqm.garnet"
    # Then I get an error saying the device is description-only
    with pytest.raises(IntegrationError, match="description-only"):
        await QDMIProvider().submit("mqt.sc.iqm.garnet", BELL, shots=10)


async def test_cancel_a_job():
    provider = QDMIProvider()

    # Given a submitted job
    job = await provider.submit(SIMULATOR, LONG, shots=100_000)

    # When I cancel it
    status = await provider.cancel(job)

    # Then its status becomes CANCELED
    assert status == JobStatus.CANCELED
    assert await provider.get_status(job) == JobStatus.CANCELED
    with pytest.raises(IntegrationError, match="canceled"):
        await provider.get_result(job)


async def test_cancel_a_job_that_already_finished():
    provider = QDMIProvider()
    job = await provider.submit(SIMULATOR, BELL, shots=10)
    await wait_until_finished(provider, job)

    # Then cancelling doesn't raise: the job simply stays DONE
    assert await provider.cancel(job) == JobStatus.DONE


async def test_a_job_is_looked_up_again_after_a_restart():
    # Given a job was submitted and its JobRef was saved
    job = await QDMIProvider().submit(SIMULATOR, BELL, shots=10)

    # And the provider that submitted it was thrown away (a simulated restart)
    restarted = QDMIProvider()

    # When a new provider asks for the status of that JobRef
    # Then, since the simulator can't look jobs up by id, a clear error says so
    with pytest.raises(ResourceNotFound, match="can't be found again"):
        await restarted.get_status(job)
