"""QDMI device catalogue: which devices exist and which can run jobs (SCRUM-852)."""

from unittest.mock import AsyncMock

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.sources.qdmi import QDMIIntegration

from .qdmi_fakes import FakeDevice, FakeDriver, UnopenableDevice, qpu_with

SIMULATOR = "mqt.ddsim.default"


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


async def test_describe_one_device(qpu):
    device = await qpu.get_device(SIMULATOR)

    assert device.id == SIMULATOR
    assert device.name
    assert device.num_qubits > 0
    assert device.runnable


async def test_a_device_that_does_not_take_openqasm_3_cannot_run_jobs():
    qpu = qpu_with(FakeDriver({"chip.only": FakeDevice(formats=())}))

    device = await qpu.get_device("chip.only")

    assert not device.runnable


async def test_an_unknown_device_is_not_found(qpu):
    with pytest.raises(ResourceNotFound, match="does.not.exist"):
        await qpu.get_device("does.not.exist")


async def test_an_unknown_device_is_never_opened():
    driver = FakeDriver({"chip.only": FakeDevice(formats=())})
    qpu = qpu_with(driver)

    with pytest.raises(ResourceNotFound):
        await qpu.get_device("does.not.exist")

    assert driver.opened == []


async def test_an_installed_device_that_cannot_be_opened_is_an_integration_error():
    braket = UnopenableDevice(RuntimeError("Allocating QDMI session: Fatal error."))
    qpu = qpu_with(FakeDriver({"amazon.braket.sv1": braket}))

    with pytest.raises(IntegrationError, match="amazon.braket.sv1") as failure:
        await qpu.get_device("amazon.braket.sv1")

    assert not isinstance(failure.value, ResourceNotFound)
