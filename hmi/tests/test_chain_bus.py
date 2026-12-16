import pytest

from factory_hmi.core.chain_session import _verify_bus


@pytest.mark.parametrize(
    "selected,wired", [([6], [6]), ([2, 6], []), ([2, 6], [2, 6, 7]), ([2, 6], [6, 2])]
)
def test_broadcast_bus_must_match_wired_and_observed_addresses(selected, wired):
    rows = [{"motor_id": address, "online": True} for address in (2, 6)]
    with pytest.raises(RuntimeError, match="广播"):
        _verify_bus(rows, selected, wired)
    _verify_bus(rows, [2, 6], [2, 6])
    _verify_bus(rows, [6])


@pytest.mark.parametrize("extra", [{"drive_enabled": True}, {"error_id": 1}, {"online": False}])
def test_unhealthy_motor_cannot_be_selected(extra):
    row = {"motor_id": 6, "online": True, **extra}
    with pytest.raises(RuntimeError, match="6"):
        _verify_bus([row], [6])
