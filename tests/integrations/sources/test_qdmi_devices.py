"""QDMI: the devices MQT Core can reach, and what each one is.

Like test_qdmi.py, these use the real MQT Core and the devices it ships with.
"""

import logging
from unittest.mock import AsyncMock

import pytest
from mqt.core import qdmi

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import IntegrationError, ResourceNotFound
from q99_utils.integrations.sources.qdmi import QDMIIntegration

SIMULATOR = "mqt.ddsim.default"
# Describes an IQM chip, but can't run jobs.
CHIP_ONLY = "mqt.sc.iqm.garnet"
# Installed, but fails when it's opened. Only DriverWithABrokenDevice has it.
BROKEN = "q99.broken"


class DriverWithABrokenDevice:
    """MQT's real driver, plus one installed device that fails when it's opened.

    A real broken device can only be added before MQT is first used, so this
    stub adds it. It fails the way MQT does: when opened, not when listed.
    """

    def registered_device_ids(self) -> list[str]:
        return [*qdmi.builtin_driver.registered_device_ids(), BROKEN]

    def open_device(self, device_id: str, *, token: str | None = None) -> qdmi.Device:
        if device_id == BROKEN:
            raise RuntimeError("Allocating QDMI session: A fatal error.")
        return qdmi.builtin_driver.open_device(device_id, token=token)


def our_log_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [record for record in caplog.records if record.name.startswith("q99_utils")]


@pytest.fixture
def qpu():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock())


@pytest.fixture
def qpu_with_a_broken_device():
    return QDMIIntegration(source=SourceEnum.qdmi, um_sdk=AsyncMock(), driver=DriverWithABrokenDevice())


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


async def test_an_installed_device_that_cannot_be_opened_is_an_integration_error(qpu_with_a_broken_device):
    with pytest.raises(IntegrationError, match=BROKEN) as failure:
        await qpu_with_a_broken_device.get_device(BROKEN)

    # It's installed, so retrying after a fix may work: not "not found".
    assert not isinstance(failure.value, ResourceNotFound)


async def test_list_the_installed_devices(qpu):
    # The devices that ship inside mqt-core 4.2.1. An MQT upgrade, or installing
    # another device package (Braket, IBM), changes this list: update it and
    # the table in q99_utils/integrations/QUANTUM.md together.
    runnable_by_id = {device.id: device.runnable for device in await qpu.list_devices()}

    assert runnable_by_id == {
        "mqt.ddsim.default": True,
        "mqt.sc.default": False,
        "mqt.sc.ibm.heron": False,
        "mqt.sc.ibm.nighthawk": False,
        "mqt.sc.iqm.emerald": False,
        "mqt.sc.iqm.garnet": False,
    }


async def test_a_device_that_cannot_be_opened_is_left_out_of_the_list(qpu_with_a_broken_device):
    listed = [device.id for device in await qpu_with_a_broken_device.list_devices()]

    assert BROKEN not in listed
    assert SIMULATOR in listed


async def test_listing_is_logged(qpu, caplog):
    with caplog.at_level(logging.INFO, logger="q99_utils"):
        await qpu.list_devices()

    [line] = our_log_lines(caplog)
    assert line.levelno == logging.INFO
    assert "6 QDMI devices, 1 can run jobs" in line.getMessage()


async def test_a_device_left_out_of_the_list_is_a_warning(qpu_with_a_broken_device, caplog):
    with caplog.at_level(logging.INFO, logger="q99_utils"):
        await qpu_with_a_broken_device.list_devices()

    [warning] = [line for line in our_log_lines(caplog) if line.levelno == logging.WARNING]
    assert BROKEN in warning.getMessage()
    assert "A fatal error" in warning.getMessage()


@pytest.mark.parametrize("device_id", ["does.not.exist", BROKEN])
async def test_describing_a_device_that_fails_logs_nothing(qpu_with_a_broken_device, caplog, device_id):
    # The host gets the error and decides what to log.
    with caplog.at_level(logging.DEBUG, logger="q99_utils"), pytest.raises(IntegrationError):
        await qpu_with_a_broken_device.get_device(device_id)

    assert our_log_lines(caplog) == []
