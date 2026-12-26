"""Check the local entry pairing and the Home Assistant platform wiring."""

from pathlib import Path
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
import pytest

from custom_components.bold.bold_access import load_entry_config

from .conftest import (
    GATEWAY,
    LOCK,
    LOCK_ENTITY,
    LOCK_ID,
    FakeBluetooth,
    setup_integration,
)


def test_local_pairing(tmp_path: Path) -> None:
    """Require a numeric cylinder and a button, with no default activation."""
    path = tmp_path / "bold_entry.json"
    assert load_entry_config(str(path)) == (None, "")
    path.write_text('{"cylinder": 1, "gate": "button.gate"}')
    assert load_entry_config(str(path)) == (1, "button.gate")
    for value in (
        '{"cylinder": true, "gate": "button.gate"}',
        '{"cylinder": 1, "gate": "lock.front_door"}',
    ):
        path.write_text(value)
        with pytest.raises(HomeAssistantError, match="Invalid cylinder"):
            load_entry_config(str(path))


async def test_entry_pairing(
    hass: HomeAssistant,
    fake_bluetooth: FakeBluetooth,
    setup_credentials,
    mock_config_entry,
    aioclient_mock,
) -> None:
    """Check that the configured cylinder gains diagnostics without sending a command."""
    with patch(
        "custom_components.bold.load_entry_config",
        return_value=(LOCK_ID, "button.gate"),
    ):
        await setup_integration(
            hass, mock_config_entry, aioclient_mock, [LOCK, GATEWAY]
        )
    assert (
        hass.states.get(LOCK_ENTITY).attributes["preconexion_resultado"] == "Sin probar"
    )
    assert len(hass.states.async_entity_ids("select")) == 3
    assert fake_bluetooth.sent == []
