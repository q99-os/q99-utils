"""QDMI: quantum computers and simulators reached through MQT Core's QDMI driver."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.qpu import JobStatus, QPUInterface
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.qdmi import QDMIIntegration

SIMULATOR = "mqt.ddsim.default"

BELL = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""


@pytest.fixture
def integration():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


async def wait_until_done(integration, job, timeout_s=30.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while (status := await integration.get_status(job)) is not JobStatus.DONE:
        assert asyncio.get_running_loop().time() < deadline, f"job still {status} after {timeout_s} s"
        await asyncio.sleep(0.05)


def test_qdmi_is_a_registered_integration():
    assert get_integration_class(SourceEnum.qdmi) is QDMIIntegration


def test_qdmi_is_a_quantum_computer_integration(integration):
    assert isinstance(integration, QPUInterface)


async def test_a_bell_circuit_runs_on_the_simulator(integration):
    job = await integration.submit(SIMULATOR, BELL, shots=1000)
    await wait_until_done(integration, job)

    result = await integration.get_result(job)

    assert set(result.counts) <= {"00", "11"}
    assert sum(result.counts.values()) == 1000
