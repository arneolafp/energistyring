"""Energistyring — holder timesforbruket under nettleiens effekttrinn.

Nettleien har en effektkomponent som beregnes ut fra de høyeste timesforbrukene
(kWh/h) i måneden. Går én eneste time over trinnet, betaler du for hele måneden
i det neste. Integrasjonen måler, regner ut hvor timen ligger an til å havne, og
kutter laster i prioritert rekkefølge når det trengs.

Kontrollogikken ligger i peak_guard.py. Den kjenner ikke Home Assistant — den
snakker med omverdenen gjennom fem metoder på en adapter, slik at den kan
testes uten en kjørende HA. Den ble opprinnelig skrevet for AppDaemon, og det
var nettopp den grenseflaten som gjorde flyttingen hit billig.
"""

from __future__ import annotations

import logging

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers import config_validation as cv
from homeassistant.util import dt as dt_util

from .const import CONF_GRID_TOKEN, DOMAIN, SUBENTRY_LOAD
from .coordinator import EnergistyringCoordinator
from .datasources import ImportSource, absorb_readings
from .history_import import async_read_source
from .load_types import classify, clean_for_type, dropped_fields

PLATFORMS: list[Platform] = [
    Platform.SENSOR,
    Platform.BINARY_SENSOR,
    Platform.SWITCH,
    Platform.SELECT,
    Platform.NUMBER,
]

type EnergistyringConfigEntry = ConfigEntry[EnergistyringCoordinator]

_LOGGER = logging.getLogger(__name__)

SERVICE_IMPORT_HISTORY = "import_history"
CONF_ENERGY_ENTITY = "energy_entity"
CONF_HOUR_OFFSET = "hour_offset"
CONF_REPLACE = "replace"

SERVICE_SET_DAY_PEAK = "set_day_peak"
CONF_DATE = "date"
CONF_KWH = "kwh"
CONF_HOUR = "hour"

SET_DAY_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_DATE): cv.date,
        vol.Required(CONF_KWH): vol.Coerce(float),
        vol.Optional(CONF_HOUR, default=-1): vol.All(
            vol.Coerce(int), vol.Range(min=-1, max=23)
        ),
    }
)

IMPORT_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_ENERGY_ENTITY): cv.entity_id,
        vol.Optional(CONF_HOUR_OFFSET, default=-1): vol.All(
            vol.Coerce(int), vol.Range(min=-2, max=2)
        ),
        vol.Optional(CONF_REPLACE, default=False): cv.boolean,
    }
)


def _migrate_loads(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Flytt gamle «laster» til typen de egentlig er.

    Home Assistant kan ikke bytte type på en underoppføring. Den fjernes og
    legges inn igjen med samme id, navn og innhold. Ingen entiteter henger på
    underoppføringene, så ingenting annet følger med ut.

    Går noe galt, legges den gamle tilbake som den var. Styringen regner den
    gamle typen som last, så det verste som kan skje er at en oppføring
    fortsatt heter «Last».
    """
    # pylint: disable=import-outside-toplevel
    from types import MappingProxyType

    from homeassistant.config_entries import ConfigSubentry

    for old in list(entry.subentries.values()):
        if old.subentry_type != SUBENTRY_LOAD:
            continue
        load_type = classify(old.data, old.title)
        dropped = dropped_fields(load_type, old.data)
        new = ConfigSubentry(
            data=MappingProxyType(clean_for_type(load_type, old.data)),
            subentry_id=old.subentry_id,
            subentry_type=load_type,
            title=old.title,
            unique_id=old.unique_id,
        )
        try:
            hass.config_entries.async_remove_subentry(entry, old.subentry_id)
            hass.config_entries.async_add_subentry(entry, new)
        except Exception:  # noqa: BLE001 - en mislykket flytting skal ikke stoppe oppsettet
            _LOGGER.exception(
                "Energistyring: kunne ikke flytte lasten «%s» til typen %s",
                old.title,
                load_type,
            )
            if old.subentry_id not in entry.subentries:
                hass.config_entries.async_add_subentry(entry, old)
            continue
        _LOGGER.warning(
            "Energistyring: lasten «%s» er nå av typen %s%s",
            old.title,
            load_type,
            f" — felter typen ikke har er fjernet: {', '.join(dropped)}"
            if dropped
            else "",
        )


async def async_setup_entry(hass: HomeAssistant, entry: EnergistyringConfigEntry) -> bool:
    # Fram til 1.8.0 lå tokenet til nettselskapet blant innstillingene, der
    # det følger med i klartekst når de leses ut. Det hører hjemme i `data`,
    # som innlogginger ellers. Flyttes her, før noen lytter på endringer.
    if CONF_GRID_TOKEN in entry.options:
        options = dict(entry.options)
        token = options.pop(CONF_GRID_TOKEN)
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_GRID_TOKEN: token}, options=options
        )

    # Også før noen lytter: hver flytting er en endring av oppføringen.
    # Inndelingen er oppsett, ikke styring. Svikter den helt, skal vakten
    # likevel starte, med lastene slik de lå.
    try:
        _migrate_loads(hass, entry)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Energistyring: flyttingen av laster til typer feilet")

    coordinator = EnergistyringCoordinator(hass, entry)
    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    await coordinator.async_load_events()
    await coordinator.async_load_loads()

    # Started after the platforms, so the entities exist and have told the
    # guard their ids before the first tick runs.
    coordinator.async_start()
    entry.async_on_unload(coordinator.async_stop)

    # Edits to the ladder or the settings should take effect without a restart.
    entry.async_on_unload(entry.add_update_listener(_async_reload))

    _async_register_services(hass)
    return True


def _async_register_services(hass: HomeAssistant) -> None:
    if hass.services.has_service(DOMAIN, SERVICE_IMPORT_HISTORY):
        return

    async def _import_history(call: ServiceCall) -> None:
        """Fyll inn månedens døgntopper fra langtidsstatistikken.

        Kildene som er satt opp under Datagrunnlag hentes av seg selv. Denne
        tjenesten er for engangstilfellene: en annen sensor, eller en
        forskyvning som må prøves ut.
        """
        now = dt_util.as_local(dt_util.utcnow())
        source = ImportSource(
            call.data[CONF_ENERGY_ENTITY],
            call.data[CONF_HOUR_OFFSET],
            call.data[CONF_REPLACE],
            "tjenestekall",
        )
        reading = await async_read_source(hass, source, now)

        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            taken = absorb_readings(coordinator.tariff_peaks, [reading])
            coordinator.refresh()
            _LOGGER.info(
                "Energistyring: hentet %d av %d døgn fra %s",
                taken[source.entity_id],
                len(reading.peaks),
                source.entity_id,
            )

    async def _set_day_peak(call: ServiceCall) -> None:
        """Legg inn en verifisert døgntopp, typisk hentet fra Elhub."""
        from .metering import DayPeak

        day = call.data[CONF_DATE].isoformat()
        # Låst: en verdi satt for hånd skal ikke løftes tilbake av neste
        # automatiske henting fra egen måler.
        peak = DayPeak(
            kwh=call.data[CONF_KWH],
            hour=call.data[CONF_HOUR],
            suspect=False,
            locked=True,
        )
        for entry in hass.config_entries.async_entries(DOMAIN):
            coordinator = getattr(entry, "runtime_data", None)
            if coordinator is None:
                continue
            coordinator.tariff_peaks.set_day(day, peak)
            coordinator.refresh()
            _LOGGER.info("Energistyring: %s satt til %.3f kWh", day, peak.kwh)

    hass.services.async_register(
        DOMAIN, SERVICE_IMPORT_HISTORY, _import_history, schema=IMPORT_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_DAY_PEAK, _set_day_peak, schema=SET_DAY_SCHEMA
    )


async def async_unload_entry(hass: HomeAssistant, entry: EnergistyringConfigEntry) -> bool:
    # Regnskapet lagres før utlastingen: en endring i innstillingene laster
    # integrasjonen på nytt, og uten dette glemte den både hva som var
    # levert og at en last var slått på for hånd.
    try:
        await entry.runtime_data.async_save_loads()
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Energistyring: kunne ikke lagre lastregnskapet")
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_reload(hass: HomeAssistant, entry: EnergistyringConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
