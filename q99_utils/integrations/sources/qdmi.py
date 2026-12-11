"""Quantum computers and simulators reached through MQT Core's QDMI driver."""

from q99_utils.enums import SourceEnum
from q99_utils.integrations.core.registry import register
from q99_utils.integrations.core.source import SourceIntegrationInterface


@register(SourceEnum.qdmi)
class QDMIIntegration(SourceIntegrationInterface):
    pass
