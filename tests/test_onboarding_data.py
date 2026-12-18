import pytest
from pydantic import ValidationError

from q99_utils.models import OnboardingData


@pytest.mark.parametrize("stored, read", [(5432, "5432"), ("5432", "5432"), (None, None)])
def test_port_reads_as_text(stored, read):
    assert OnboardingData(source="postgresql", port=stored).port == read


def test_port_refuses_a_bool():
    with pytest.raises(ValidationError):
        OnboardingData(source="postgresql", port=True)
