import pytest

from cubeplex.services.write_approval import requires_consent


@pytest.mark.parametrize("risk", ["read", "draft", "allow"])
def test_allowed_actions(risk: str) -> None:
    assert not requires_consent(risk, restricted=False, trial=False)


@pytest.mark.parametrize("risk", ["allow", "confirm", "unknown", "payment"])
def test_no_write_escalation(risk: str) -> None:
    with pytest.raises(PermissionError):
        requires_consent(risk, restricted=True, trial=False)
    assert requires_consent(risk, restricted=False, trial=True)
    assert requires_consent(risk, restricted=False, trial=False) == (risk != "allow")
