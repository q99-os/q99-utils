"""Quantum company connection probes never submit a paid job."""

import sys
from types import ModuleType
from unittest.mock import MagicMock, patch

import pytest

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.quantum_providers import (
    AmazonBraketIntegration, IBMQuantumIntegration, _braket_devices, _ibm_backends,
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
    with pytest.raises(CredentialValidationError):
        _braket_devices(data)


def _ibm_sdk(monkeypatch):
    sdk = ModuleType("qiskit_ibm_runtime")
    errors = ModuleType("qiskit_ibm_runtime.exceptions")
    errors.IBMAccountError = type("IBMAccountError", (Exception,), {})
    errors.IBMInputValueError = type("IBMInputValueError", (Exception,), {})
    errors.IBMNotAuthorizedError = type("IBMNotAuthorizedError", (Exception,), {})
    sdk.QiskitRuntimeService = MagicMock()
    monkeypatch.setitem(sys.modules, "qiskit_ibm_runtime", sdk)
    monkeypatch.setitem(sys.modules, "qiskit_ibm_runtime.exceptions", errors)
    return sdk, errors


def test_ibm_probe_uses_the_supplied_key_and_lists_backends(monkeypatch):
    data = OnboardingData(source=SourceEnum.ibm_quantum, integration_type="qpu", api_key="test-key")
    sdk, _ = _ibm_sdk(monkeypatch)
    _ibm_backends(data)

    sdk.QiskitRuntimeService.assert_called_once_with(channel="ibm_quantum_platform", token="test-key", instance=None)
    sdk.QiskitRuntimeService.return_value.backends.assert_called_once_with()


def test_ibm_rejects_an_invalid_key(monkeypatch):
    data = OnboardingData(source=SourceEnum.ibm_quantum, integration_type="qpu", api_key="invalid")
    sdk, errors = _ibm_sdk(monkeypatch)
    sdk.QiskitRuntimeService.side_effect = errors.IBMNotAuthorizedError("denied")
    with pytest.raises(CredentialValidationError):
        _ibm_backends(data)


def test_braket_probe_uses_the_selected_region_without_submitting():
    data = OnboardingData(source=SourceEnum.amazon_braket, integration_type="qpu", aws_region="us-east-1")
    with patch("boto3.Session") as session:
        _braket_devices(data)

    session.assert_called_once_with(aws_access_key_id=None, aws_secret_access_key=None, region_name="us-east-1")
    session.return_value.client.return_value.search_devices.assert_called_once_with(filters=[], maxResults=1)


def test_braket_denied_access_is_reported_as_invalid_credentials():
    from botocore.exceptions import ClientError

    data = OnboardingData(source=SourceEnum.amazon_braket, integration_type="qpu", aws_region="us-east-1")
    denied = ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "SearchDevices")
    with patch("boto3.Session") as session:
        session.return_value.client.return_value.search_devices.side_effect = denied
        with pytest.raises(CredentialValidationError):
            _braket_devices(data)


def test_braket_unexpected_error_remains_an_integration_error():
    data = OnboardingData(source=SourceEnum.amazon_braket, integration_type="qpu", aws_region="us-east-1")
    with patch("boto3.Session", side_effect=RuntimeError("transport failed")):
        with pytest.raises(IntegrationError):
            _braket_devices(data)
