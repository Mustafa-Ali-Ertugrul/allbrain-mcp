from types import SimpleNamespace

import pytest

from allbrain.security.quarantine import filter_quarantined


@pytest.mark.parametrize("as_dict", [True, False])
def test_transformed_quarantine_flag_is_honored(as_dict: bool) -> None:
    data = {"id": "poison", "payload": {"goal": "needle"}, "quarantined": True}
    event = data if as_dict else SimpleNamespace(**data)
    assert filter_quarantined([event]) == []
    assert filter_quarantined([event], {"poison"}) == [event]


def test_raw_quarantine_flag_is_honored() -> None:
    event = {"id": "poison", "payload": {"_meta": {"quarantined": True}}, "quarantined": False}
    assert filter_quarantined([event]) == []
    assert filter_quarantined([event], {"poison"}) == [event]
