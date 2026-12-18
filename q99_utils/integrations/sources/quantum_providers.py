"""Read-only connection probes for the company quantum providers."""

from __future__ import annotations

import asyncio

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.exceptions import CredentialValidationError, IntegrationError
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.core.source import SourceIntegrationInterface
from q99_utils.models import OnboardingData


def _ibm_backends(data: OnboardingData) -> None:
    try:
        from qiskit_ibm_runtime import QiskitRuntimeService
        from qiskit_ibm_runtime.exceptions import (
            IBMAccountError, IBMInputValueError, IBMNotAuthorizedError,
        )
    except ImportError as exc:
        raise IntegrationError("IBM Quantum support is not installed.") from exc

    try:
        service = QiskitRuntimeService(
            channel="ibm_quantum_platform",
            token=data.api_key,
            instance=data.instance_id or None,
        )
        service.backends()
    except (IBMAccountError, IBMInputValueError, IBMNotAuthorizedError) as exc:
        raise CredentialValidationError(
            "IBM Quantum rejected the API key or instance.", source="ibm_quantum",
        ) from exc
    except Exception as exc:
        raise IntegrationError("IBM Quantum connection test failed.") from exc


@register(SourceEnum.ibm_quantum)
class IBMQuantumIntegration(SourceIntegrationInterface):
    async def test_connection(self, data: OnboardingData) -> bool:
        if not data.api_key or not data.api_key.strip():
            raise CredentialValidationError("IBM Quantum requires an API key.", source="ibm_quantum")
        await asyncio.to_thread(_ibm_backends, data)
        return True


def _braket_devices(data: OnboardingData) -> None:
    try:
        import boto3
        from botocore.config import Config
        from botocore.exceptions import (
            ClientError, NoCredentialsError, PartialCredentialsError,
            SSOTokenLoadError, UnauthorizedSSOTokenError,
        )
    except ImportError as exc:
        raise IntegrationError("Amazon Braket support is not installed.") from exc

    key, secret = data.aws_key, data.aws_secret
    if bool(key) != bool(secret):
        raise CredentialValidationError(
            "AWS access key and secret must be supplied together.", source="amazon_braket",
        )

    try:
        session = boto3.Session(
            aws_access_key_id=key or None,
            aws_secret_access_key=secret or None,
            region_name=data.aws_region,
        )
        client = session.client(
            "braket",
            config=Config(connect_timeout=5, read_timeout=10, retries={"max_attempts": 1}),
        )
        client.search_devices(filters=[], maxResults=1)
    except (NoCredentialsError, PartialCredentialsError, SSOTokenLoadError, UnauthorizedSSOTokenError) as exc:
        raise CredentialValidationError(
            "AWS credentials are unavailable or expired.", source="amazon_braket",
        ) from exc
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code in {"AccessDeniedException", "AccessDenied", "UnrecognizedClientException", "InvalidClientTokenId", "ExpiredTokenException"}:
            raise CredentialValidationError(
                "AWS denied access to Amazon Braket devices.", source="amazon_braket",
            ) from exc
        raise IntegrationError("Amazon Braket connection test failed.") from exc
    except Exception as exc:
        raise IntegrationError("Amazon Braket connection test failed.") from exc


@register(SourceEnum.amazon_braket)
class AmazonBraketIntegration(SourceIntegrationInterface):
    async def test_connection(self, data: OnboardingData) -> bool:
        if not data.aws_region or not data.aws_region.strip():
            raise CredentialValidationError("Amazon Braket requires an AWS region.", source="amazon_braket")
        await asyncio.to_thread(_braket_devices, data)
        return True
