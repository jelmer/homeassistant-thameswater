"""Tests for the Thames Water config flow."""

from __future__ import annotations

from collections.abc import Generator
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant import config_entries, data_entry_flow
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry
from thameswaterapi import AuthenticationError

from custom_components.thames_water.const import DOMAIN
from custom_components.thames_water.sensor import LONDON_TZ

CREDENTIALS = {"username": "someone@example.com", "password": "hunter2"}


@pytest.fixture
def mock_recorder_before_hass() -> Generator[None]:
    """Stand in for the recorder the manifest depends on.

    The integration lists `recorder` so the sensor platform can write
    statistics. Nothing in the config flow reaches it, and setting a real one
    up needs a database prepared before `hass` exists, which the autouse
    fixture enabling custom integrations rules out.
    """
    with patch(
        "homeassistant.components.recorder.async_setup",
        return_value=True,
    ):
        yield


async def _start(hass: HomeAssistant) -> str:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return result["flow_id"]


class _Client:
    """A signed-in client whose account lookup fails the way the site does."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.account_number = 12345678

    def get_account_numbers(self) -> list[int]:
        raise self._error


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (AuthenticationError("session rejected"), "invalid_auth"),
        (OSError("connection reset"), "cannot_connect"),
    ],
)
async def test_a_failure_listing_accounts_aborts_with_a_reason(
    hass: HomeAssistant,
    error: Exception,
    reason: str,
) -> None:
    """A failure after sign-in names its cause rather than escaping the flow."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        return_value=_Client(error),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == reason


async def test_a_failure_to_sign_in_is_logged(
    hass: HomeAssistant,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """`cannot_connect` tells the user to read the log, so write to it."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        side_effect=OSError("connection reset"),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}
    assert "connection reset" in caplog.text


class _AccountClient:
    """A client that signs in and lists an account, then fails on the detail."""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.account_number = 12345678

    def get_account_numbers(self) -> list[int]:
        return [self.account_number]

    def get_account(self) -> object:
        raise self._error


async def test_a_failure_loading_the_account_aborts_with_a_reason(
    hass: HomeAssistant,
) -> None:
    """The account lookup after the listing is guarded too."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        return_value=_AccountClient(OSError("connection reset")),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "cannot_connect"


class _MeterClient(_AccountClient):
    """A client that reaches the meter step before failing."""

    def get_account(self) -> object:
        return SimpleNamespace(is_smart_metered=True)

    def get_meter_numbers(self) -> list[str]:
        raise self._error


async def test_a_failure_listing_meters_aborts_with_a_reason(
    hass: HomeAssistant,
) -> None:
    """The meter listing is the last blocking call the flow makes."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        return_value=_MeterClient(AuthenticationError("session expired")),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "invalid_auth"


class _NoMeterClient(_AccountClient):
    """A smart-metered account that lists no meters."""

    def get_account(self) -> object:
        return SimpleNamespace(is_smart_metered=True)

    def get_meter_numbers(self) -> list[str]:
        return []


async def test_an_empty_meter_list_is_an_answer_not_a_failure(
    hass: HomeAssistant,
) -> None:
    """No meters is a reported error on the form, not an abort."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        return_value=_NoMeterClient(OSError("unused")),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["type"] == data_entry_flow.FlowResultType.FORM
    assert result["step_id"] == "meter"
    assert result["errors"] == {"base": "no_meters"}


class _ReadyClient(_AccountClient):
    """A smart-metered account with one meter."""

    def get_account(self) -> object:
        return SimpleNamespace(is_smart_metered=True)

    def get_meter_numbers(self) -> list[str]:
        return ["meter-1"]


async def test_the_meter_step_does_not_ask_for_a_refresh_interval(
    hass: HomeAssistant,
    mock_recorder_before_hass: None,
) -> None:
    """Choosing the meter is all that is left to ask, and all that is stored."""
    flow_id = await _start(hass)
    with (
        patch(
            "custom_components.thames_water.config_flow."
            "ThamesWaterConfigFlow._authenticate",
            return_value=_ReadyClient(OSError("unused")),
        ),
        patch("custom_components.thames_water.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)
        assert result["step_id"] == "meter"
        assert list(result["data_schema"].schema) == ["meter_id", "history_days"]

        result = await hass.config_entries.flow.async_configure(
            flow_id, {"meter_id": "meter-1", "history_days": 30}
        )

    assert result["type"] == data_entry_flow.FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        **CREDENTIALS,
        "account_number": "12345678",
        "meter_id": "meter-1",
        "import_from": (
            datetime.now(LONDON_TZ).date() - timedelta(days=30)
        ).isoformat(),
    }


class _TwoAccountClient(_ReadyClient):
    """A login with two accounts at different addresses, one moved out of."""

    def get_account_numbers(self) -> list[int]:
        return [12345678, 87654321]

    def get_account(self) -> object:
        address = SimpleNamespace(fullAddress=f"{self.account_number} High Street")
        return SimpleNamespace(
            is_smart_metered=True,
            hasMovedOut=self.account_number == 12345678,
            property=SimpleNamespace(address=address),
        )


async def test_accounts_are_offered_by_their_address(hass: HomeAssistant) -> None:
    """Each account is named by its property's address, marked if moved out."""
    flow_id = await _start(hass)
    with patch(
        "custom_components.thames_water.config_flow."
        "ThamesWaterConfigFlow._authenticate",
        return_value=_TwoAccountClient(OSError("unused")),
    ):
        result = await hass.config_entries.flow.async_configure(flow_id, CREDENTIALS)

    assert result["step_id"] == "account"
    assert result["data_schema"].schema["account_number"].container == {
        "12345678": "[moved out] 12345678 High Street",
        "87654321": "87654321 High Street",
    }


async def test_reauth_keeps_a_password_only_once_it_signs_in(
    hass: HomeAssistant,
    mock_recorder_before_hass: None,
) -> None:
    """A rejected password stays on the form, and an accepted one is stored."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={**CREDENTIALS, "account_number": "12345678", "meter_id": "meter-1"},
    )
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"

    with (
        patch(
            "custom_components.thames_water.config_flow."
            "ThamesWaterConfigFlow._authenticate",
            side_effect=[AuthenticationError("wrong password"), None],
        ) as authenticate,
        patch("custom_components.thames_water.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "still wrong"}
        )
        assert result["type"] == data_entry_flow.FlowResultType.FORM
        assert result["errors"] == {"base": "invalid_auth"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"password": "correct horse"}
        )

    assert result["type"] == data_entry_flow.FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert authenticate.call_args.args == (CREDENTIALS["username"], "correct horse")
    assert entry.data["password"] == "correct horse"
