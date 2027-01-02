"""Config flow for Energistyring.

Two things are configured here: the settings (which power sensor to measure,
which tariff step to steer at, how fast to regulate), and the shedding ladder
as one subentry per load. Loads sharing a priority are shed together, and
lower numbers are shed first.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    ConfigSubentryFlow,
    OptionsFlow,
    SubentryFlowResult,
)
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import selector

from .const import (
    CONF_DEADLINE_ENTITY,
    CONF_DEMAND_CAPACITY,
    CONF_DEMAND_CURRENT,
    CONF_DEMAND_KWH_PER_PERSON,
    CONF_DEMAND_KWH_PER_UNIT,
    CONF_DEMAND_MIN_HOURS,
    CONF_DEMAND_PERSONS,
    CONF_DEMAND_TARGET,
    CONF_HOURS_ENTITY,
    CONF_MAX_PRICE_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_SCHEDULE_ENABLED_ENTITY,
    CONF_TARIFF_DAY,
    CONF_TARIFF_DAY_END,
    CONF_TARIFF_DAY_START,
    CONF_TARIFF_NIGHT,
    CONF_TARIFF_STEPS,
    CONF_FIXED_CAP,
    CONF_FIXED_CONSUMPTION,
    CONF_FIXED_PRICE,
    CONF_ENABLED,
    CONF_GRID_ENERGY,
    CONF_GRID_METERING_POINT,
    CONF_GRID_PROVIDER,
    CONF_GRID_TOKEN,
    CONF_INTERVAL,
    CONF_METER_ENERGY,
    CONF_OUTDOOR_TEMP,
    CONF_WEATHER,
    CONF_MIN_SHED,
    CONF_PLAN_RESERVE,
    CONF_EVENT_ENTITIES,
    CONF_EVENT_TOPIC,
    CONF_POWER_SOURCE,
    CONF_RESTORE_MARGIN,
    CONF_SETTLE,
    CONF_SMOOTHING,
    DEFAULT_INTERVAL,
    DEFAULT_MIN_SHED,
    DEFAULT_RESTORE_MARGIN,
    DEFAULT_SETTLE,
    DEFAULT_SMOOTHING,
    CONF_ENTITY,
    CONF_EXTERNAL_SETPOINT,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_POWER_KW,
    CONF_PRIORITY,
    CONF_REDUCE_DEGREES,
    CONF_SETPOINT_ENTITY,
    CONF_TEMP_ENTITY,
    DEFAULT_MIN_TEMP,
    DEFAULT_POWER_KW,
    DEFAULT_PRIORITY,
    DEFAULT_REDUCE_DEGREES,
    DOMAIN,
    SECTION_EVENTS,
    SECTION_GUARD,
    SECTION_SOURCES,
    SECTION_TARIFF,
    SUBENTRY_LOAD,
)
from .datasources import flatten_sections, split_token
from .load_types import (
    LOAD_TYPES,
    SUBENTRY_CHARGER,
    SUBENTRY_SWITCH,
    SUBENTRY_THERMOSTAT,
    SUBENTRY_WATER_HEATER,
    TYPE_DOMAIN,
    TYPE_FIELDS,
    clean_for_type,
)
from .grid_providers import PROVIDER_NONE, PROVIDERS


def _clean(user_input: dict[str, Any]) -> dict[str, Any]:
    """Dropp tomme felter, så «ikke satt» betyr at nøkkelen mangler."""
    return {k: v for k, v in user_input.items() if v not in (None, "")}


def _is_climate(entity_id: str | None) -> bool:
    return bool(entity_id) and entity_id.startswith("climate.")


def _prefill(key: str, defaults: dict[str, Any]) -> dict[str, Any]:
    """Forhåndsutfyll et entitetsfelt uten å gjøre None til en verdi.

    `default=None` på en entitetsvelger gjør at feltet må validere None, og
    velgeren svarer «Entity None is neither a valid entity ID nor a valid
    UUID». Et valgfritt felt blir da umulig å la stå tomt. suggested_value
    fyller ut uten å kreve noe; står feltet tomt, uteblir nøkkelen fra
    svaret, som er akkurat det «ikke satt» skal bety.

    Merk at verdien i skjemaet må være en naken Selector. Pakkes den inn i
    vol.Any for å tåle None, gjenkjenner ikke grensesnittet den lenger som
    entitetsvelger, og feltet rendres feil eller ikke i det hele tatt.
    """
    value = defaults.get(key)
    return {"suggested_value": value} if value is not None else {}


def _base_schema(
    defaults: dict[str, Any] | None = None,
    domain: str | list[str] | None = None,
) -> vol.Schema:
    """Feltene som gjelder enhver last, uansett om den er bryter eller varme."""
    d = defaults or {}
    domain = domain or ["switch", "climate"]
    return vol.Schema(
        {
            vol.Required(
                CONF_ENTITY, description=_prefill(CONF_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain=domain)
            ),
            vol.Required(
                CONF_PRIORITY, default=d.get(CONF_PRIORITY, DEFAULT_PRIORITY)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=99, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_ENABLED, default=d.get(CONF_ENABLED, True)): bool,
            vol.Required(
                CONF_POWER_KW, default=d.get(CONF_POWER_KW, DEFAULT_POWER_KW)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.1, max=25, step=0.1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_POWER_ENTITY, description=_prefill(CONF_POWER_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="power")
            ),
        }
    )


def _climate_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Bare for klimaentiteter. En bryter har verken settpunkt eller grader."""
    d = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_SETPOINT_ENTITY, description=_prefill(CONF_SETPOINT_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Required(
                CONF_REDUCE_DEGREES, default=d.get(CONF_REDUCE_DEGREES, DEFAULT_REDUCE_DEGREES)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.5, max=10, step=0.5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_MIN_TEMP, default=d.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP)
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=5, max=25, step=0.5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_TEMP_ENTITY, description=_prefill(CONF_TEMP_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(
                    domain="sensor", device_class="temperature"
                )
            ),
            vol.Required(
                CONF_EXTERNAL_SETPOINT,
                default=d.get(CONF_EXTERNAL_SETPOINT, False),
            ): selector.BooleanSelector(),
        }
    )



def _switch_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Prisplanlegging. Bare for brytere, og bare hvis man vil.

    En bryterlast som skal gå et visst antall timer før en frist, og som ikke
    bryr seg om *når*, kan legges i døgnets billigste intervaller. Et rom kan
    ikke: det skal holde en temperatur, ikke rekke et antall timer.

    Alt her er valgfritt. Står fristen tom, er lasten bare en kuttkandidat for
    vakten, slik den var før.
    """
    d = defaults or {}
    return vol.Schema(
        {
            vol.Optional(
                CONF_DEADLINE_ENTITY, description=_prefill(CONF_DEADLINE_ENTITY, d)
            ): selector.EntitySelector(
                # Tall = klokketime hvert døgn. Dato og tid = én bestemt frist.
                selector.EntitySelectorConfig(
                    domain=["input_number", "input_datetime"]
                )
            ),
            vol.Optional(
                CONF_HOURS_ENTITY, description=_prefill(CONF_HOURS_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_ENERGY_ENTITY, description=_prefill(CONF_ENERGY_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor", device_class="energy")
            ),
            vol.Optional(
                CONF_MAX_PRICE_ENTITY, description=_prefill(CONF_MAX_PRICE_ENTITY, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_SCHEDULE_ENABLED_ENTITY,
                description=_prefill(CONF_SCHEDULE_ENABLED_ENTITY, d),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_boolean")
            ),
            vol.Optional(
                CONF_DEMAND_MIN_HOURS,
                description=_prefill(CONF_DEMAND_MIN_HOURS, d),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_DEMAND_PERSONS, description=_prefill(CONF_DEMAND_PERSONS, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_DEMAND_KWH_PER_PERSON,
                description=_prefill(CONF_DEMAND_KWH_PER_PERSON, d),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_DEMAND_TARGET, description=_prefill(CONF_DEMAND_TARGET, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_DEMAND_CURRENT, description=_prefill(CONF_DEMAND_CURRENT, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Optional(
                CONF_DEMAND_KWH_PER_UNIT,
                description=_prefill(CONF_DEMAND_KWH_PER_UNIT, d),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
            vol.Optional(
                CONF_DEMAND_CAPACITY,
                description=_prefill(CONF_DEMAND_CAPACITY, d),
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="input_number")
            ),
        }
    )


def _type_schema(load_type: str, defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Ett skjema per lasttype: de felles feltene, og typens egne.

    Feltene hentes fra de to skjemaene som alt finnes, så en velger er
    definert ett sted. Typen bestemmer bare hvilke som er med, og rekkefølgen.
    """
    d = defaults or {}
    fields: dict[Any, Any] = dict(_base_schema(d, TYPE_DOMAIN[load_type]).schema)
    pool = {**_climate_schema(d).schema, **_switch_schema(d).schema}
    by_key = {str(marker): marker for marker in pool}
    for key in TYPE_FIELDS[load_type]:
        marker = by_key[key]
        fields[marker] = pool[marker]
    return vol.Schema(fields)


def _box(low: float, high: float, step: float) -> selector.NumberSelector:
    return selector.NumberSelector(
        selector.NumberSelectorConfig(
            min=low, max=high, step=step, mode=selector.NumberSelectorMode.BOX
        )
    )


def _entity(domain: str) -> selector.EntitySelector:
    return selector.EntitySelector(selector.EntitySelectorConfig(domain=domain))


def _settings_schema(defaults: dict[str, Any] | None = None) -> vol.Schema:
    """Tre seksjoner: hva vi leser, hva nettet koster, hvor rask vakten er.

    Seksjonene finnes bare i skjemaet. Svaret flates ut før det lagres — se
    `flatten_sections` — så `defaults` er alltid den flate formen.

    Effekttrinn og margin er entiteter (select og number), ikke innstillinger
    her — de byttes med årstiden og hører hjemme på dashbordet.
    """
    d = defaults or {}

    sources = vol.Schema(
        {
            # Bevisst uten device_class-filter, her og på de andre sensorene.
            # Mange HAN-port-oppsett eksponerer effekt i watt uten å sette
            # device_class, og da faller måleren ut av lista uten at det er
            # åpenbart hvorfor. Feltet er påkrevd, så det må alltid gå an å
            # finne sensoren — søkefeltet i velgeren gjør jobben filteret
            # ellers ville gjort.
            vol.Required(
                CONF_POWER_SOURCE, description=_prefill(CONF_POWER_SOURCE, d)
            ): _entity("sensor"),
            # Grunnlaget for effektleddet. Begge valgfrie: uten dem bygger
            # grunnlaget seg opp fra det vakten selv måler, og hull etter
            # nedetid blir stående.
            vol.Optional(
                CONF_METER_ENERGY, description=_prefill(CONF_METER_ENERGY, d)
            ): _entity("sensor"),
            vol.Optional(
                CONF_GRID_ENERGY, description=_prefill(CONF_GRID_ENERGY, d)
            ): _entity("sensor"),
            # Nettselskapets API, for dem som ikke har en sensor derfra.
            # Tokenet fylles aldri ut på forhånd: det lagres utenfor
            # innstillingene og sendes ikke tilbake til skjemaet. Tomt felt
            # betyr «behold det som er lagret».
            vol.Optional(
                CONF_GRID_PROVIDER, default=d.get(CONF_GRID_PROVIDER, PROVIDER_NONE)
            ): selector.SelectSelector(
                selector.SelectSelectorConfig(
                    options=[PROVIDER_NONE, *PROVIDERS],
                    translation_key=CONF_GRID_PROVIDER,
                    mode=selector.SelectSelectorMode.DROPDOWN,
                )
            ),
            vol.Optional(CONF_GRID_TOKEN): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Optional(
                CONF_GRID_METERING_POINT,
                description=_prefill(CONF_GRID_METERING_POINT, d),
            ): selector.TextSelector(),
            # Valgfri. Uten den finnes ingen prisplanlegging, og vakten
            # kjører alene — en fullgod installasjon.
            vol.Optional(
                CONF_PRICE_ENTITY, description=_prefill(CONF_PRICE_ENTITY, d)
            ): _entity("sensor"),
            vol.Optional(
                CONF_OUTDOOR_TEMP, description=_prefill(CONF_OUTDOOR_TEMP, d)
            ): _entity("sensor"),
            vol.Optional(
                CONF_WEATHER, description=_prefill(CONF_WEATHER, d)
            ): _entity("weather"),
        }
    )

    # Energileddet. Null betyr at planen rangerer på ren spotpris, som er
    # riktig bare så lenge leddet er lite.
    tariff = vol.Schema(
        {
            vol.Optional(
                CONF_TARIFF_DAY, default=d.get(CONF_TARIFF_DAY, 0.0)
            ): _box(0, 5, 0.001),
            vol.Optional(
                CONF_TARIFF_NIGHT, default=d.get(CONF_TARIFF_NIGHT, 0.0)
            ): _box(0, 5, 0.001),
            vol.Optional(
                CONF_TARIFF_DAY_START, default=d.get(CONF_TARIFF_DAY_START, 6)
            ): _box(0, 23, 1),
            vol.Optional(
                CONF_TARIFF_DAY_END, default=d.get(CONF_TARIFF_DAY_END, 22)
            ): _box(1, 24, 1),
            vol.Optional(
                CONF_TARIFF_STEPS, description=_prefill(CONF_TARIFF_STEPS, d)
            ): selector.TextSelector(),
            vol.Optional(
                CONF_FIXED_PRICE, default=d.get(CONF_FIXED_PRICE, 0.0)
            ): _box(0, 10, 0.0001),
            vol.Optional(
                CONF_FIXED_CAP, default=d.get(CONF_FIXED_CAP, 0.0)
            ): _box(0, 100000, 1),
            vol.Optional(
                CONF_FIXED_CONSUMPTION,
                description=_prefill(CONF_FIXED_CONSUMPTION, d),
            ): _entity("sensor"),
        }
    )

    guard = vol.Schema(
        {
            vol.Required(
                CONF_INTERVAL, default=d.get(CONF_INTERVAL, DEFAULT_INTERVAL)
            ): _box(5, 300, 5),
            vol.Required(
                CONF_SMOOTHING, default=d.get(CONF_SMOOTHING, DEFAULT_SMOOTHING)
            ): _box(0, 600, 10),
            vol.Required(
                CONF_RESTORE_MARGIN,
                default=d.get(CONF_RESTORE_MARGIN, DEFAULT_RESTORE_MARGIN),
            ): _box(0, 3, 0.1),
            vol.Required(
                CONF_MIN_SHED, default=d.get(CONF_MIN_SHED, DEFAULT_MIN_SHED)
            ): _box(0, 1800, 30),
            vol.Required(
                CONF_SETTLE, default=d.get(CONF_SETTLE, DEFAULT_SETTLE)
            ): _box(0, 600, 10),
            vol.Required(
                CONF_PLAN_RESERVE, default=d.get(CONF_PLAN_RESERVE, 0.0)
            ): _box(0, 25, 0.1),
        }
    )

    # Hendelsene. Begge valgfrie: uten emne går de bare på Home Assistants
    # hendelsesbuss, og uten entiteter følges ingen tilstander.
    events = vol.Schema(
        {
            vol.Optional(
                CONF_EVENT_TOPIC, description=_prefill(CONF_EVENT_TOPIC, d)
            ): selector.TextSelector(),
            vol.Optional(
                CONF_EVENT_ENTITIES, description=_prefill(CONF_EVENT_ENTITIES, d)
            ): selector.EntitySelector(
                selector.EntitySelectorConfig(multiple=True)
            ),
        }
    )

    # Kildene står åpne: der ligger det eneste påkrevde valget. De to andre
    # har brukbare standardverdier og kan stå sammenlagt.
    return vol.Schema(
        {
            vol.Required(SECTION_SOURCES): section(sources, {"collapsed": False}),
            vol.Required(SECTION_TARIFF): section(tariff, {"collapsed": True}),
            vol.Required(SECTION_GUARD): section(guard, {"collapsed": True}),
            vol.Required(SECTION_EVENTS): section(events, {"collapsed": True}),
        }
    )


def _title_for(hass, data: dict[str, Any]) -> str:
    """Name the subentry after the entity, so the list reads well."""
    entity_id = data.get(CONF_ENTITY, "")
    state = hass.states.get(entity_id) if entity_id else None
    name = state.name if state else entity_id
    return f"{int(data.get(CONF_PRIORITY, DEFAULT_PRIORITY)):02d} · {name}"


class EnergistyringConfigFlow(ConfigFlow, domain=DOMAIN):
    """Only one entry — the ladder lives in its subentries."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_settings_schema())
        options, token = split_token(flatten_sections(user_input), None)
        return self.async_create_entry(
            title="Energistyring",
            data={CONF_GRID_TOKEN: token} if token else {},
            options=options,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return EnergistyringOptionsFlow()

    @classmethod
    @callback
    def async_get_supported_subentry_types(
        cls, config_entry: ConfigEntry
    ) -> dict[str, type[ConfigSubentryFlow]]:
        types: dict[str, type[ConfigSubentryFlow]] = {
            key: TYPE_HANDLERS[key] for key in LOAD_TYPES
        }
        # Den gamle typen tilbys bare så lenge noe fortsatt ligger på den —
        # altså hvis en flytting ikke gikk. Ellers ville «Legg til last»
        # stått som en femte knapp uten mening.
        if any(
            sub.subentry_type == SUBENTRY_LOAD
            for sub in config_entry.subentries.values()
        ):
            types[SUBENTRY_LOAD] = LoadSubentryFlowHandler
        return types


class EnergistyringOptionsFlow(OptionsFlow):
    """Endre måler, trinn og reguleringsparametre i ettertid."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="init", data_schema=_settings_schema(dict(self.config_entry.options))
            )
        entry = self.config_entry
        options, token = split_token(
            flatten_sections(user_input), entry.data.get(CONF_GRID_TOKEN)
        )
        data = {k: v for k, v in entry.data.items() if k != CONF_GRID_TOKEN}
        if token:
            data[CONF_GRID_TOKEN] = token
        if data != dict(entry.data):
            self.hass.config_entries.async_update_entry(entry, data=data)
        return self.async_create_entry(data=options)


class LoadSubentryFlowHandler(ConfigSubentryFlow):
    """Legg til eller endre én last.

    To steg: entiteten velges først, og varmefeltene vises bare når det
    faktisk er en klimaentitet. En bryter har ikke settpunkt, og skal ikke
    bli spurt om ett.
    """

    def __init__(self) -> None:
        super().__init__()
        self._data: dict[str, Any] = {}
        self._reconfigure = False

    # -- opprett -------------------------------------------------------

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(step_id="user", data_schema=_base_schema())
        self._data = _clean(user_input)
        if _is_climate(self._data.get(CONF_ENTITY)):
            return await self.async_step_climate()
        return await self.async_step_switch()

    async def async_step_switch(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="switch", data_schema=_switch_schema(self._data)
            )
        self._data.update(_clean(user_input))
        return self._finish()

    async def async_step_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="climate", data_schema=_climate_schema(self._data)
            )
        self._data.update(_clean(user_input))
        return self._finish()

    # -- endre ---------------------------------------------------------

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        self._reconfigure = True
        current = dict(self._get_reconfigure_subentry().data)
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure", data_schema=_base_schema(current)
            )
        # Start fra det lagrede, så varmefelter ikke forsvinner underveis.
        self._data = {**current, **_clean(user_input)}
        if _is_climate(self._data.get(CONF_ENTITY)):
            return await self.async_step_reconfigure_climate()
        # Byttet fra varme til bryter: varmefeltene er ikke lenger relevante.
        for key in (
            CONF_SETPOINT_ENTITY,
            CONF_REDUCE_DEGREES,
            CONF_MIN_TEMP,
            CONF_TEMP_ENTITY,
            CONF_EXTERNAL_SETPOINT,
        ):
            self._data.pop(key, None)
        return await self.async_step_reconfigure_switch()

    async def async_step_reconfigure_switch(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure_switch", data_schema=_switch_schema(self._data)
            )
        # Tømte felter skal bli tomme, ikke falle tilbake på det lagrede.
        for key in (
            CONF_DEADLINE_ENTITY,
            CONF_HOURS_ENTITY,
            CONF_MAX_PRICE_ENTITY,
            CONF_SCHEDULE_ENABLED_ENTITY,
            CONF_DEMAND_MIN_HOURS,
            CONF_DEMAND_PERSONS,
            CONF_DEMAND_KWH_PER_PERSON,
            CONF_DEMAND_TARGET,
            CONF_DEMAND_CURRENT,
            CONF_DEMAND_KWH_PER_UNIT,
        ):
            self._data.pop(key, None)
        self._data.update(_clean(user_input))
        return self._finish()

    async def async_step_reconfigure_climate(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure_climate", data_schema=_climate_schema(self._data)
            )
        # Et tømt settpunkt skal faktisk bli tomt, ikke falle tilbake på det
        # lagrede. Derfor fjernes det først, og settes bare hvis det kom med.
        self._data.pop(CONF_SETPOINT_ENTITY, None)
        self._data.pop(CONF_TEMP_ENTITY, None)
        self._data.update(_clean(user_input))
        # Byttet fra bryter til varme: et rom har ingen frist å rekke.
        for key in (
            CONF_DEADLINE_ENTITY,
            CONF_HOURS_ENTITY,
            CONF_MAX_PRICE_ENTITY,
            CONF_SCHEDULE_ENABLED_ENTITY,
            CONF_DEMAND_MIN_HOURS,
            CONF_DEMAND_PERSONS,
            CONF_DEMAND_KWH_PER_PERSON,
            CONF_DEMAND_TARGET,
            CONF_DEMAND_CURRENT,
            CONF_DEMAND_KWH_PER_UNIT,
        ):
            self._data.pop(key, None)
        return self._finish()

    # -- lagring -------------------------------------------------------

    def _finish(self) -> SubentryFlowResult:
        title = _title_for(self.hass, self._data)
        if self._reconfigure:
            return self.async_update_and_abort(
                self._get_entry(),
                self._get_reconfigure_subentry(),
                title=title,
                data=self._data,
            )
        return self.async_create_entry(title=title, data=self._data)


class TypedLoadFlowHandler(ConfigSubentryFlow):
    """Legg til eller endre én last av en bestemt type. Ett steg.

    Typen er valgt idet knappen trykkes, så skjemaet trenger ikke spørre seg
    fram. Underklassene setter bare `load_type`.
    """

    load_type: str = SUBENTRY_SWITCH

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        if user_input is None:
            return self.async_show_form(
                step_id="user", data_schema=_type_schema(self.load_type)
            )
        data = clean_for_type(self.load_type, user_input)
        return self.async_create_entry(title=_title_for(self.hass, data), data=data)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> SubentryFlowResult:
        subentry = self._get_reconfigure_subentry()
        if user_input is None:
            return self.async_show_form(
                step_id="reconfigure",
                data_schema=_type_schema(self.load_type, dict(subentry.data)),
            )
        # Bare det skjemaet sendte. Et tømt felt uteblir fra svaret, og skal
        # da bli tomt — ikke falle tilbake på det som var lagret.
        data = clean_for_type(self.load_type, user_input)
        return self.async_update_and_abort(
            self._get_entry(),
            subentry,
            title=_title_for(self.hass, data),
            data=data,
        )


class ThermostatFlowHandler(TypedLoadFlowHandler):
    load_type = SUBENTRY_THERMOSTAT


class WaterHeaterFlowHandler(TypedLoadFlowHandler):
    load_type = SUBENTRY_WATER_HEATER


class ChargerFlowHandler(TypedLoadFlowHandler):
    load_type = SUBENTRY_CHARGER


class SwitchFlowHandler(TypedLoadFlowHandler):
    load_type = SUBENTRY_SWITCH


TYPE_HANDLERS: dict[str, type[ConfigSubentryFlow]] = {
    SUBENTRY_THERMOSTAT: ThermostatFlowHandler,
    SUBENTRY_WATER_HEATER: WaterHeaterFlowHandler,
    SUBENTRY_CHARGER: ChargerFlowHandler,
    SUBENTRY_SWITCH: SwitchFlowHandler,
}
