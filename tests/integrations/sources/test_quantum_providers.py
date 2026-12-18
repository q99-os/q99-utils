"""Quantum company connection probes never submit a paid job."""

from unittest.mock import MagicMock, patch

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import CredentialValidationError
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.quantum_providers import (
    AmazonBraketIntegration, IBMQuantumIntegration,
)
from q99_utils.models import OnboardingData


@pytest.mark.parametrize(
    ("source", "integration_class"),
    [(SourceEnum.ibm_quantum, IBMQuantumIntegration), (SourceEnum.amazon_braket, AmazonBraketIntegration)],
)
def test_quantum_sources_are_registered(source, integration_class):
    assert get_integration_class(source) is integration_class


@pytest.mark.asyncio
async def test_ibm_probe_lists_backends_without_submitting():
    integration = IBMQuantumIntegration(source=SourceEnum.ibm_quantum, um_sdk=MagicMock())
    data = OnboardingData(source=SourceEnum.ibm_quantum, integration_type="qpu", api_key="test-key")
    with patch("q99_utils.integrations.sources.quantum_providers._ibm_backends") as probe:
        assert await integration.test_connection(data)
    probe.assert_called_once_with(data)


@pytest.mark.asyncio
async def test_braket_probe_lists_devices_without_submitting():
    integration = AmazonBraketIntegration(source=SourceEnum.amazon_braket, um_sdk=MagicMock())
    data = OnboardingData(source=SourceEnum.amazon_braket, integration_type="qpu", aws_region="us-east-1")
    with patch("q99_utils.integrations.sources.quantum_providers._braket_devices") as probe:
        assert await integration.test_connection(data)
    probe.assert_called_once_with(data)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source", "fields"),
    [(SourceEnum.ibm_quantum, {}), (SourceEnum.amazon_braket, {})],
)
async def test_missing_required_identity_is_rejected(source, fields):
    integration_class = get_integration_class(source)
    integration = integration_class(source=source, um_sdk=MagicMock())
    data = OnboardingData(source=source, integration_type="qpu", **fields)
    with pytest.raises(CredentialValidationError):
        await integration.test_connection(data)


def test_braket_rejects_half_of_static_key_pair():
    data = OnboardingData(
        source=SourceEnum.amazon_braket, integration_type="qpu",
        aws_region="us-east-1", aws_key="test-key",
    )
    from q99_utils.integrations.sources.quantum_providers import _braket_devices

    with pytest.raises(CredentialValidationError):
        _braket_devices(data)
