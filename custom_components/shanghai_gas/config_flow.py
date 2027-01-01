import hashlib
import re

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import BillError, Client
from .coordinator import DOMAIN


class GasFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1
    reauth = False

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return Options()

    async def async_step_reauth(self, entry_data):
        self.reauth = True
        return await self.async_step_user()

    async def async_step_user(self, user_input=None):
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=vol.Schema({}))
        return await self.challenge()

    async def challenge(self, error=None):
        self.client = Client(async_get_clientsession(self.hass))
        try:
            self.ident, self.image = await self.client.captcha()
        except BillError as exc:
            return self.async_show_form(
                step_id="user", data_schema=vol.Schema({}), errors={"base": exc.reason}
            )
        return self.login_form(error)

    def login_form(self, error):
        hidden = selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        )
        return self.async_show_form(
            step_id="login",
            description_placeholders={
                "image": f'<img src="{self.image}" alt="Captcha" />'
            },
            data_schema=vol.Schema(
                {
                    vol.Required("mobile"): str,
                    vol.Required("password"): hidden,
                    vol.Required("answer"): str,
                }
            ),
            errors={"base": error} if error else {},
        )

    async def async_step_login(self, user_input=None):
        if not user_input:
            return self.login_form(None)
        mobile = user_input["mobile"].strip()
        answer = user_input["answer"].strip()
        if (
            not re.fullmatch("1[0-9]{10}", mobile)
            or not answer
            or not user_input["password"]
        ):
            return self.login_form("invalid_input")
        try:
            pairs = await self.client.login(
                mobile, user_input["password"], self.ident, answer
            )
        except BillError as exc:
            return self.async_show_form(
                step_id="user", data_schema=vol.Schema({}), errors={"base": exc.reason}
            )
        self.image = self.ident = None
        if self.reauth:
            old = self._get_reauth_entry().data
            pair = (old["account"], old["company"])
            if pair not in pairs:
                return self.async_abort(reason="wrong_account")
            pairs = [pair]
        self.pairs = {str(i): p for i, p in enumerate(pairs, 1)}
        return await self.async_step_account()

    async def async_step_account(self, user_input=None):
        errors = {}
        detail = ""
        if user_input:
            pair = self.pairs.get(user_input["choice"])
            if pair is None:
                return self.async_abort(reason="wrong_account")
            account, company = pair
            uid = hashlib.sha256(f"{company}:{account}".encode()).hexdigest()
            await self.async_set_unique_id(uid)
            if self.reauth:
                self._abort_if_unique_id_mismatch()
            else:
                self._abort_if_unique_id_configured()
            self.client.account, self.client.company = pair
            try:
                await self.client.fetch()
            except BillError as exc:
                if exc.reason == "invalid_auth":
                    return self.async_show_form(
                        step_id="user",
                        data_schema=vol.Schema({}),
                        errors={"base": "invalid_auth"},
                    )
                errors["base"] = exc.reason
                detail = exc.detail
            else:
                data = dict(account=account, company=company, token=self.client.token)
                if self.reauth:
                    return self.async_update_reload_and_abort(
                        self._get_reauth_entry(), data=data
                    )
                return self.async_create_entry(
                    title=f"上海燃气 {company} {uid[:6]}", data=data
                )
        names = {
            i: f"{i} · {c} · ****{a[-4:] if len(a) > 4 else ''}"
            for i, (a, c) in self.pairs.items()
        }
        return self.async_show_form(
            step_id="account",
            description_placeholders={"detail": detail},
            data_schema=vol.Schema({vol.Required("choice"): vol.In(names)}),
            errors=errors,
        )


class Options(config_entries.OptionsFlowWithReload):
    async def async_step_init(self, user_input=None):
        schema = vol.Schema(
            {
                vol.Required(
                    "hours", default=self.config_entry.options.get("hours", 24)
                ): vol.All(vol.Coerce(int), vol.Range(min=24, max=168))
            }
        )
        if user_input is not None:
            return self.async_create_entry(data=schema(user_input))
        return self.async_show_form(step_id="init", data_schema=schema)
