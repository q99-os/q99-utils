"""QDMI: quantum computers and simulators reached through MQT Core's QDMI driver."""

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.registry import get_integration_class
from q99_utils.integrations.sources.qdmi import QDMIIntegration


def test_qdmi_is_a_registered_integration():
    assert get_integration_class(SourceEnum.qdmi) is QDMIIntegration
