from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ZiggoModemApi, ZiggoModemApiError, ZiggoModemAuthError
from .const import (
    CONF_DOWNSTREAM_POWER_MAX,
    CONF_DOWNSTREAM_POWER_MIN,
    CONF_DOWNSTREAM_SNR_MIN,
    CONF_HOST,
    CONF_LANGUAGE,
    CONF_PASSWORD,
    CONF_SCAN_INTERVAL,
    CONF_UPSTREAM_POWER_MAX,
    CONF_USERNAME,
    CONF_VERBOSE_DIAGNOSTICS,
    DEFAULT_DOWNSTREAM_POWER_MAX,
    DEFAULT_DOWNSTREAM_POWER_MIN,
    DEFAULT_DOWNSTREAM_SNR_MIN,
    DEFAULT_HOST,
    DEFAULT_LANGUAGE,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_UPSTREAM_POWER_MAX,
    DEFAULT_VERBOSE_DIAGNOSTICS,
    DOMAIN,
    LANGUAGE_EN,
    LANGUAGE_NL,
)
from .data import ZiggoModemConfigEntry

LANGUAGE_SELECTOR = {
    LANGUAGE_NL: "Nederlands",
    LANGUAGE_EN: "English",
}


def _create_api(
    hass: HomeAssistant,
    host: str,
    username: str,
    password: str,
) -> ZiggoModemApi:
    """Create an API client using Home Assistant's shared web session."""
    return ZiggoModemApi(
        host,
        username,
        password,
        async_get_clientsession(hass, verify_ssl=False),
    )


class ZiggoModemConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Ziggo Modem."""

    VERSION = 2

    async def async_step_user(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            username = user_input.get(CONF_USERNAME, "")
            password = user_input[CONF_PASSWORD]
            language = user_input[CONF_LANGUAGE]

            api = _create_api(self.hass, host, username, password)

            try:
                await api.async_login()
            except ZiggoModemAuthError:
                errors["base"] = "invalid_auth"
            except ZiggoModemApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001 - Keep unexpected errors in the setup form.
                errors["base"] = "unknown"
            finally:
                await api.async_close()

            if not errors:
                if any(
                    other.data.get(CONF_HOST) == host
                    or other.options.get(CONF_HOST) == host
                    for other in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                await self.async_set_unique_id(host)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=f"Ziggo Modem ({host})",
                    data={
                        CONF_HOST: host,
                        CONF_USERNAME: username,
                        CONF_PASSWORD: password,
                    },
                    options={
                        CONF_SCAN_INTERVAL: DEFAULT_SCAN_INTERVAL,
                        CONF_DOWNSTREAM_POWER_MIN: DEFAULT_DOWNSTREAM_POWER_MIN,
                        CONF_DOWNSTREAM_POWER_MAX: DEFAULT_DOWNSTREAM_POWER_MAX,
                        CONF_DOWNSTREAM_SNR_MIN: DEFAULT_DOWNSTREAM_SNR_MIN,
                        CONF_UPSTREAM_POWER_MAX: DEFAULT_UPSTREAM_POWER_MAX,
                        CONF_VERBOSE_DIAGNOSTICS: DEFAULT_VERBOSE_DIAGNOSTICS,
                        CONF_LANGUAGE: language,
                    },
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=DEFAULT_HOST): str,
                    vol.Optional(CONF_USERNAME, default=""): str,
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD,
                        )
                    ),
                    vol.Required(
                        CONF_LANGUAGE,
                        default=DEFAULT_LANGUAGE,
                    ): vol.In(LANGUAGE_SELECTOR),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Update the modem address without replacing the config entry."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}

        if user_input is not None:
            host = user_input[CONF_HOST]
            if any(
                other.entry_id != entry.entry_id
                and (
                    other.data.get(CONF_HOST) == host
                    or other.options.get(CONF_HOST) == host
                )
                for other in self._async_current_entries()
            ):
                errors["base"] = "already_configured"
            else:
                api = _create_api(
                    self.hass,
                    host,
                    entry.data.get(CONF_USERNAME, ""),
                    entry.data[CONF_PASSWORD],
                )
                try:
                    await api.async_login()
                except ZiggoModemAuthError:
                    errors["base"] = "invalid_auth"
                except ZiggoModemApiError:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001 - Keep unexpected errors in the setup form.
                    errors["base"] = "unknown"
                finally:
                    await api.async_close()

            if not errors:
                self.hass.config_entries.async_update_entry(entry, unique_id=host)
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates={CONF_HOST: host},
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_HOST,
                        default=entry.data[CONF_HOST],
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self,
        entry_data: Mapping[str, Any],
    ) -> ConfigFlowResult:
        """Start reauthentication for an existing config entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self,
        user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Validate and store replacement modem credentials."""
        entry = self._get_reauth_entry()
        host = entry.data[CONF_HOST]
        current_username = entry.data.get(CONF_USERNAME, "")
        errors: dict[str, str] = {}

        if user_input is not None:
            username = user_input.get(CONF_USERNAME, "")
            password = user_input[CONF_PASSWORD]
            api = _create_api(self.hass, host, username, password)

            try:
                await api.async_login()
            except ZiggoModemAuthError:
                errors["base"] = "invalid_auth"
            except ZiggoModemApiError:
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001 - Keep unexpected errors in the setup form.
                errors["base"] = "unknown"
            finally:
                await api.async_close()

            if not errors:
                await self.async_set_unique_id(entry.unique_id or host)
                self._abort_if_unique_id_mismatch()

                credential_updates = {
                    CONF_USERNAME: username,
                    CONF_PASSWORD: password,
                }
                return self.async_update_reload_and_abort(
                    entry,
                    data_updates=credential_updates,
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(
                        CONF_USERNAME,
                        default=current_username,
                    ): str,
                    vol.Required(CONF_PASSWORD): selector.TextSelector(
                        selector.TextSelectorConfig(
                            type=selector.TextSelectorType.PASSWORD,
                        )
                    ),
                }
            ),
            errors=errors,
            description_placeholders={"host": host},
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: ZiggoModemConfigEntry,
    ) -> ZiggoModemOptionsFlow:
        return ZiggoModemOptionsFlow()


class ZiggoModemOptionsFlow(config_entries.OptionsFlowWithReload):
    """Handle Ziggo Modem options."""

    async def async_step_init(self, user_input=None) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        current_scan_interval = self.config_entry.options.get(
            CONF_SCAN_INTERVAL,
            DEFAULT_SCAN_INTERVAL,
        )
        current_verbose_diagnostics = self.config_entry.options.get(
            CONF_VERBOSE_DIAGNOSTICS,
            DEFAULT_VERBOSE_DIAGNOSTICS,
        )
        current_language = self.config_entry.options.get(
            CONF_LANGUAGE,
            DEFAULT_LANGUAGE,
        )
        current_downstream_power_min = self.config_entry.options.get(
            CONF_DOWNSTREAM_POWER_MIN,
            DEFAULT_DOWNSTREAM_POWER_MIN,
        )
        current_downstream_power_max = self.config_entry.options.get(
            CONF_DOWNSTREAM_POWER_MAX,
            DEFAULT_DOWNSTREAM_POWER_MAX,
        )
        current_downstream_snr_min = self.config_entry.options.get(
            CONF_DOWNSTREAM_SNR_MIN,
            DEFAULT_DOWNSTREAM_SNR_MIN,
        )
        current_upstream_power_max = self.config_entry.options.get(
            CONF_UPSTREAM_POWER_MAX,
            DEFAULT_UPSTREAM_POWER_MAX,
        )

        if user_input is not None:
            return self.async_create_entry(
                title="",
                data={
                    CONF_SCAN_INTERVAL: user_input[CONF_SCAN_INTERVAL],
                    CONF_DOWNSTREAM_POWER_MIN: user_input[CONF_DOWNSTREAM_POWER_MIN],
                    CONF_DOWNSTREAM_POWER_MAX: user_input[CONF_DOWNSTREAM_POWER_MAX],
                    CONF_DOWNSTREAM_SNR_MIN: user_input[CONF_DOWNSTREAM_SNR_MIN],
                    CONF_UPSTREAM_POWER_MAX: user_input[CONF_UPSTREAM_POWER_MAX],
                    CONF_VERBOSE_DIAGNOSTICS: user_input[CONF_VERBOSE_DIAGNOSTICS],
                    CONF_LANGUAGE: user_input[CONF_LANGUAGE],
                },
            )

        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_SCAN_INTERVAL,
                        default=current_scan_interval,
                    ): vol.All(vol.Coerce(int), vol.Range(min=5, max=3600)),
                    vol.Required(
                        CONF_DOWNSTREAM_POWER_MIN,
                        default=current_downstream_power_min,
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=-30, max=-0.1),
                    ),
                    vol.Required(
                        CONF_DOWNSTREAM_POWER_MAX,
                        default=current_downstream_power_max,
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=0.1, max=30),
                    ),
                    vol.Required(
                        CONF_DOWNSTREAM_SNR_MIN,
                        default=current_downstream_snr_min,
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=20, max=50),
                    ),
                    vol.Required(
                        CONF_UPSTREAM_POWER_MAX,
                        default=current_upstream_power_max,
                    ): vol.All(
                        vol.Coerce(float),
                        vol.Range(min=30, max=65),
                    ),
                    vol.Required(
                        CONF_VERBOSE_DIAGNOSTICS,
                        default=current_verbose_diagnostics,
                    ): bool,
                    vol.Required(
                        CONF_LANGUAGE,
                        default=current_language,
                    ): vol.In(LANGUAGE_SELECTOR),
                }
            ),
            errors=errors,
        )
