from unittest.mock import patch

import pytest
from homeassistant import config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.helpers import (
    device_registry,
    entity,
    entity_registry,
    frame,
    translation,
)

from custom_components.shanghai_gas import api, config_flow, diagnostics
from custom_components.shanghai_gas.coordinator import DOMAIN

from .test_api import ROWS, session


@pytest.fixture
async def hass(tmp_path):
    instance = HomeAssistant(str(tmp_path))
    instance.config.skip_pip = True
    instance.config_entries = config_entries.ConfigEntries(instance, {})
    loader.async_setup(instance)

    for helper in (frame, entity, translation, device_registry):
        helper.async_setup(instance)
    await instance.config_entries.async_initialize()
    await device_registry.async_load(instance, load_empty=True)
    await entity_registry.async_load(instance, load_empty=True)

    mock = session(
        resultCode="0000",
        imgid="test",
        base64Image="iVBORw0KGgo=",
        token="synthetic-session",
        accountList=[
            dict(accountId="EXAMPLE-PD", customerId="SYNTH-PD", companyCode="PD"),
            dict(accountId="EXAMPLE-DZ", customerId="SYNTH-DZ", companyCode="DZ"),
        ],
        bills=ROWS,
    )
    with (
        patch.object(config_flow, "async_get_clientsession", return_value=mock),
        patch(
            "custom_components.shanghai_gas.async_get_clientsession",
            return_value=mock,
        ),
    ):
        yield instance
    await instance.async_block_till_done()
    await instance.async_stop(force=True)


async def submit(hass, choice="1", entry=None):
    flow = hass.config_entries.flow
    ctx = (
        {"source": "user"}
        if entry is None
        else {
            "source": "reauth",
            "entry_id": entry.entry_id,
            "unique_id": entry.unique_id,
        }
    )
    form = await flow.async_init(
        DOMAIN, context=ctx, data=entry.data if entry else None
    )
    assert form["step_id"] == "user"
    fid = form["flow_id"]
    login = await flow.async_configure(fid, {})
    assert "data:image/png" in login["description_placeholders"]["image"]
    select = await flow.async_configure(
        fid, {"mobile": "1" + "0" * 10, "password": "fictitious", "answer": "test"}
    )
    assert select["step_id"] == "account"
    assert "EXAMPLE" not in str(select["data_schema"])
    return await flow.async_configure(fid, {"choice": choice})


async def test_lifecycle(hass):
    entry = (await submit(hass))["result"]
    await hass.async_block_till_done()
    assert entry.state == config_entries.ConfigEntryState.LOADED
    assert entry.data["company"] == "PD" and set(entry.data) == {
        "account",
        "company",
        "token",
    }
    assert (await submit(hass))["reason"] == "already_configured"
    second = (await submit(hass, "2"))["result"]
    await hass.async_block_till_done()
    assert second.data["company"] == "DZ"
    sensors = hass.states.async_all("sensor")
    assert len(sensors) == 40
    assert sum(s.attributes.get("state_class") == "total" for s in sensors) == 2
    assert all("EXAMPLE" not in str(s) for s in sensors)
    assert any(s.attributes.get("unit_of_measurement") == "m³" for s in sensors)
    assert any(s.attributes.get("unit_of_measurement") == "CNY" for s in sensors)
    diag = await diagnostics.async_get_config_entry_diagnostics(hass, entry)
    assert "EXAMPLE" not in str(diag) and "synthetic-session" not in str(diag)
    c = entry.runtime_data
    with patch.object(api.Client, "fetch", side_effect=api.Temporary):
        await c.async_refresh()
    assert sum(s.state == "unavailable" for s in hass.states.async_all("sensor")) == 20
    await c.async_refresh()
    assert all(s.state != "unavailable" for s in hass.states.async_all("sensor"))
    opt = hass.config_entries.options
    form = await opt.async_init(entry.entry_id)
    await opt.async_configure(form["flow_id"], {"hours": 48})
    await hass.async_block_till_done()
    assert entry.runtime_data.update_interval.total_seconds() == 172800
    assert (await submit(hass, entry=entry))["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    for item in (entry, second):
        assert await hass.config_entries.async_unload(item.entry_id)


@pytest.mark.parametrize(
    "error", [api.NoBills, api.Temporary, api.Unauthorized, api.BillError]
)
async def test_no_entry(hass, error):
    with patch.object(api.Client, "fetch", side_effect=error):
        result = await submit(hass)
    assert result["type"] == "form" and not hass.config_entries.async_entries(DOMAIN)


async def test_login_failure(hass):
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": "user"})
    fid = form["flow_id"]
    await flow.async_configure(fid, {})
    with patch.object(api.Client, "login", side_effect=api.Unauthorized) as login:
        result = await flow.async_configure(
            fid, {"mobile": "1" + "0" * 10, "password": "sample", "answer": "wrong"}
        )
        assert result["step_id"] == "user" and result["errors"] == {
            "base": "invalid_auth"
        }
        assert login.await_count == 1
    assert not hass.config_entries.async_entries(DOMAIN)
    assert (await flow.async_configure(fid, {}))["step_id"] == "login"


async def test_safe_account_failure(hass):
    mock = session(
        resultCode="0000",
        imgid="test",
        base64Image="iVBORw0KGgo=",
        token="synthetic-session",
        accountList=[
            dict(accountId="EXAMPLE-PD", customerId="SYNTH-PD", companyCode="PD")
        ],
        bills=[dict(ROWS[1], price="secret-value")],
    )
    with patch.object(config_flow, "async_get_clientsession", return_value=mock):
        result = await submit(hass)
    assert result["step_id"] == "account"
    assert result["description_placeholders"] == {"detail": "price.text"}
    assert result["errors"] == {"base": "invalid_response"}
    assert "secret-value" not in str(result) and "synthetic-session" not in str(result)
    assert not hass.config_entries.async_entries(DOMAIN)


async def test_energy_setup_and_reload(hass):
    from .test_energy import A, B, C

    def data(*rows):
        return tuple(
            dict(
                annual=None,
                amount=None,
                price=None,
                tier1_usage=None,
                tier1_amount=None,
                tier2_usage=None,
                tier2_amount=None,
                tier3_usage=None,
                tier3_amount=None,
                next_date=None,
                issued=None,
                due=None,
                status=None,
                **row,
            )
            for row in rows
        )

    with patch.object(api.Client, "fetch", return_value=data(B, A)):
        entry = (await submit(hass))["result"]
        await hass.async_block_till_done()
        (meter,) = [
            s
            for s in hass.states.async_all("sensor")
            if s.attributes.get("state_class") == "total"
        ]
        assert float(meter.state) == 50 and meter.attributes["device_class"] == "gas"
        assert (
            meter.attributes["unit_of_measurement"] == "m³"
            and "last_reset" not in meter.attributes
        )
    with patch.object(api.Client, "fetch", return_value=data(C, B, A)):
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert float(hass.states.get(meter.entity_id).state) == 53.5
    with patch.object(api.Client, "fetch", return_value=data(B, A)):
        await entry.runtime_data.async_refresh()
        assert hass.states.get(meter.entity_id).state == "unknown"
    assert await hass.config_entries.async_unload(entry.entry_id)
