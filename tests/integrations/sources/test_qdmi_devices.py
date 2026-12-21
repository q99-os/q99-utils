"""QDMI: the devices MQT Core can reach, and what each one is.

Like test_qdmi.py, these use the real MQT Core and the devices it ships with.
"""

from unittest.mock import AsyncMock

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import ResourceNotFound
from q99_utils.integrations.sources.qdmi import QDMIIntegration

SIMULATOR = "mqt.ddsim.default"
# Describes an IQM chip, but can't run jobs.
CHIP_ONLY = "mqt.sc.iqm.garnet"


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


async def test_describe_one_device(qpu):
    device = await qpu.get_device(SIMULATOR)

    assert device.id == SIMULATOR
    assert "DDSIM" in device.name
    assert device.num_qubits > 0
    assert device.runnable


async def test_a_device_that_only_describes_a_chip_cannot_run_jobs(qpu):
    device = await qpu.get_device(CHIP_ONLY)

    assert device.num_qubits > 0
    assert not device.runnable


async def test_an_unknown_device_is_not_found(qpu):
    with pytest.raises(ResourceNotFound, match="does.not.exist"):
        await qpu.get_device("does.not.exist")
