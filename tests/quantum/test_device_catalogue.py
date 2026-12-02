"""SCRUM-852 acceptance scenarios: list and describe QDMI devices."""

import pytest

from q99_utils.integrations.core.exceptions import ResourceNotFound

pytest.importorskip("mqt.core.qdmi", reason="needs q99-utils[quantum]")

from q99_utils.quantum.qdmi import QDMIProvider  # noqa: E402


async def test_list_the_bundled_devices():
    # Given a QDMIProvider
    provider = QDMIProvider()

    # When I list devices
    devices = {device.id: device for device in await provider.list_devices()}

    # Then "mqt.ddsim.default" is listed as runnable
    assert devices["mqt.ddsim.default"].runnable

    # And description-only devices such as "mqt.sc.iqm.garnet" are listed as not runnable
    garnet = devices["mqt.sc.iqm.garnet"]
    assert not garnet.runnable
    assert garnet.program_formats == []
    assert garnet.num_qubits == 20
    assert {"cz", "measure"} <= set(garnet.native_gates)
    assert garnet.coupling_map and all(0 <= a < 20 and 0 <= b < 20 for a, b in garnet.coupling_map)


async def test_describe_one_device():
    # When I get the device "mqt.ddsim.default"
    device = await QDMIProvider().get_device("mqt.ddsim.default")

    # Then I see its qubit count and supported program formats
    assert device.num_qubits > 0
    assert "QASM3" in device.program_formats
    assert device.coupling_map is None  # a simulator connects every qubit


async def test_unknown_device():
    # When I get the device "does.not.exist"
    # Then I get a ResourceNotFound error
    with pytest.raises(ResourceNotFound, match="does.not.exist"):
        await QDMIProvider().get_device("does.not.exist")


async def test_submitting_to_an_unknown_device():
    with pytest.raises(ResourceNotFound, match="does.not.exist"):
        await QDMIProvider().submit("does.not.exist", "OPENQASM 3.0;", shots=1)
