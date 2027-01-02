"""Drives the guard: measure, compute the limit, let PeakGuard decide."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, time, timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_change,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.loader import async_get_loaded_integration
from homeassistant.helpers.start import async_at_started
from homeassistant.util import dt as dt_util

from .load_types import LOAD_SUBENTRY_TYPES, SUBENTRY_WATER_HEATER
from .const import (
    CONF_DEADLINE_ENTITY,
    CONF_DEMAND_CURRENT,
    CONF_DEMAND_KWH_PER_PERSON,
    CONF_DEMAND_CAPACITY,
    CONF_DEMAND_KWH_PER_UNIT,
    CONF_DEMAND_MIN_HOURS,
    CONF_DEMAND_PERSONS,
    CONF_DEMAND_TARGET,
    CONF_POWER_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_POWER_KW,
    CONF_TARIFF_DAY,
    CONF_TARIFF_DAY_END,
    CONF_TARIFF_DAY_START,
    CONF_TARIFF_NIGHT,
    CONF_TARIFF_STEPS,
    CONF_FIXED_CAP,
    CONF_FIXED_CONSUMPTION,
    CONF_FIXED_PRICE,
    CONF_ENTITY,
    CONF_GRID_METERING_POINT,
    CONF_GRID_PROVIDER,
    CONF_GRID_TOKEN,
    CONF_HOURS_ENTITY,
    CONF_OUTDOOR_TEMP,
    CONF_WEATHER,
    CONF_MAX_PRICE_ENTITY,
    CONF_PRICE_ENTITY,
    CONF_SCHEDULE_ENABLED_ENTITY,
    CONF_INTERVAL,
    CONF_MARGIN,
    CONF_MIN_SHED,
    CONF_PLAN_RESERVE,
    CONF_EVENT_ENTITIES,
    CONF_EVENT_TOPIC,
    CONF_POWER_SOURCE,
    CONF_RESTORE_MARGIN,
    CONF_SETTLE,
    CONF_SMOOTHING,
    CONF_STEP,
    DEFAULT_INTERVAL,
    DEFAULT_MARGIN,
    DEFAULT_MIN_SHED,
    DEFAULT_RESTORE_MARGIN,
    DEFAULT_SETTLE,
    DEFAULT_SMOOTHING,
    DOMAIN,
)
from .datasources import ROLE_GRID, Reading, absorb_readings, import_sources
from .ha_adapter import HomeAssistantAdapter
from .grid_providers import PROVIDERS
from .history_import import (
    async_read_provider,
    async_read_source,
    async_store_grid_history,
)
from .metering import (
    MIN_LIMIT,
    STEP_AUTO,
    HourlyEnergy,
    MonthlyPeaks,
    OvershootLearner,
    PowerSmoother,
    floor_from_counted_days,
    parse_capacity_steps,
    headroom_for_today,
    resolve_ceiling,
    resolve_limit,
)
from .load_resolver import LoadResolution, LoadResolver
from .baseload import BaseloadProfile
from .events import (
    GUARD_ACTION,
    HOUR_CLOSED,
    LOAD_RUN,
    STATE_CHANGED,
    EventLog,
    HourBook,
    RunTracker,
    utc_iso,
)
from .load_schedule import LAYER as PLAN_LAYER
from .load_schedule import ScheduledLoad, plan_loads
from .load_writer import LoadWriter
from .price_engine import FixedPrice, GridTariff, PriceEngine
from .peak_guard import PeakGuard
from .resolver import SetpointResolver
from .writer import SetpointWriter

_LOGGER = logging.getLogger(__name__)

# Minuttet historikken hentes på, hver time. Home Assistant gjør opp forrige
# times statistikk like etter timeskillet; ti over er den ferdig. Hver time
# og ikke én gang i døgnet, fordi vi ikke vet når nettselskapet publiserer —
# og importen er trygg å gjenta.
IMPORT_MINUTE = 10

# The guard reads its inputs off the state machine rather than being handed
# values directly. That is what let the logic move over from AppDaemon
# untouched, tests and all. Entities register their real id once created —
# see bind(): HA appends a suffix when an id is taken, and the YAML package
# still owns some of these names during migration.


class EnergistyringCoordinator:
    """One tick: read power, update meters, run the guard."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self.entry = entry
        self.adapter = HomeAssistantAdapter(hass)

        options = entry.options
        self.power_source: str | None = options.get(CONF_POWER_SOURCE)
        self.step: str = options.get(CONF_STEP, STEP_AUTO)
        self.margin: float = float(options.get(CONF_MARGIN, DEFAULT_MARGIN))
        self.interval: int = int(options.get(CONF_INTERVAL, DEFAULT_INTERVAL))

        self.smoother = PowerSmoother(
            float(options.get(CONF_SMOOTHING, DEFAULT_SMOOTHING))
        )
        self.energy = HourlyEnergy()
        # Det nettleias effektledd faktisk prises ut fra.
        self.tariff_peaks = MonthlyPeaks()
        # Fastleddets trinn, slik at det kan regnes på hva et trinn koster.
        self.capacity_steps = parse_capacity_steps(
            entry.options.get(CONF_TARIFF_STEPS)
        )
        # Energisensorene grunnlaget hentes fra, og hva siste henting ga.
        # Det siste publiseres, så en kilde som har sluttet å levere synes.
        self.import_sources = import_sources(options)
        self.last_import: list[dict[str, Any]] = []
        # Nettselskapets API, når det er valgt og har et token. Uten token
        # er valget bare et valg, og ingenting hentes. Tokenet ligger i
        # oppføringens `data`, ikke blant innstillingene.
        provider = options.get(CONF_GRID_PROVIDER)
        self.grid_provider: str | None = (
            provider
            if provider in PROVIDERS and entry.data.get(CONF_GRID_TOKEN)
            else None
        )
        self._grid_token: str = entry.data.get(CONF_GRID_TOKEN, "")
        self._grid_metering_point: str | None = options.get(CONF_GRID_METERING_POINT)
        # Én henting av gangen. Statistikken er en løpende sum, og to
        # hentinger oppå hverandre ville lagt de samme timene til to ganger.
        self._import_lock = asyncio.Lock()

        # Utetemperaturen: målt nå, og værentiteten som gir prognosen. Lest
        # inn her, men ingen regner på dem ennå — behov og virkningsgrad
        # kommer med lastmodellen.
        self.outdoor_temp_entity: str | None = options.get(CONF_OUTDOOR_TEMP)
        self.weather_entity: str | None = options.get(CONF_WEATHER)

        # Én skriver til klimaentitetene, uansett hvor mange lag som vil noe.
        # Effektvakta er foreløpig det eneste laget; prisstyring kan meldes
        # inn her senere uten at noen av dem trenger å vite om den andre.
        self.resolver = SetpointResolver()
        self.writer = SetpointWriter(self.adapter)

        # Det samme for bryterlastene: VVB, lader, varmekabler. Hit melder
        # prisstyringa ønsker når den kobles på, og vakten sitt nekt vinner.
        self.load_resolver = LoadResolver()
        self.load_writer = LoadWriter(self.adapter)

        # Prisplanleggeren. Uten en priskilde finnes den ikke, og det er en
        # gyldig installasjon: vakten alene gjør full nytte.
        price_entity = options.get(CONF_PRICE_ENTITY)
        self.price_engine = (
            PriceEngine(
                self.adapter,
                price_entity,
                self._build_tariff(options),
                self._build_fixed(options),
            )
            if price_entity
            else None
        )
        # Målerne til de planlagte lastene. Det de trekker holdes utenfor
        # grunnforbruket som læres, og bokføres per time og per kjøring.
        self._planned_meters: list[dict[str, Any]] = []
        self.scheduled_loads: list[ScheduledLoad] = self._build_scheduled_loads()
        # Lært forbruk utenom de planlagte lastene, per klokketime. Det er
        # dette som gjør effektbudsjettet til noe ingen trenger å stille på.
        self.baseload = BaseloadProfile()
        self.plan_reserve: float = float(options.get(CONF_PLAN_RESERVE, 0.0) or 0.0)
        self.plan_budget_kw: float | None = None
        self.plan_occupied: dict[datetime, float] = {}

        # Hendelsene: det styringen gjorde og hva som kom ut av det. Alltid
        # på Home Assistants hendelsesbuss; over MQTT når et emne er satt.
        # Da venter de i en kø som lagres, så et brudd ikke lager hull.
        self.event_topic: str = (
            str(options.get(CONF_EVENT_TOPIC) or "").strip().strip("/")
        )
        self.event_entities: list[str] = list(options.get(CONF_EVENT_ENTITIES) or [])
        self.events = EventLog(
            instance=hass.config.location_name or "", version=self._version()
        )
        self._event_store: Store = Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}.events"
        )
        # Regnskapet til de planlagte lastene: levert energi og kjøring for
        # hånd. Lagres så det overlever omstart og endring i innstillingene.
        self._load_store: Store = Store(
            hass, 1, f"{DOMAIN}.{entry.entry_id}.loads"
        )
        self._load_saved: dict[str, tuple] = {}
        self._hour_book = HourBook()
        self._runs = RunTracker()
        self._publishing = False
        self._prev_limit: tuple[float, str] = (0.0, "")
        self._unsub_events: Any = None

        self.guard = PeakGuard(
            self.adapter,
            {
                # Placeholders; the entities bind their real ids on creation.
                "power_entity": "",
                "hour_energy_entity": "",
                "limit_entity": "",
                "enabled_entity": "",
                "ladder_entity": "",
                "restore_margin_kwh": float(
                    options.get(CONF_RESTORE_MARGIN, DEFAULT_RESTORE_MARGIN)
                ),
                "min_shed_seconds": float(options.get(CONF_MIN_SHED, DEFAULT_MIN_SHED)),
                "settle_seconds": float(options.get(CONF_SETTLE, DEFAULT_SETTLE)),
                "stages": [],
            },
            self.resolver,
            self.load_resolver,
        )

        # Regnes ut med én gang, ikke først ved neste tick. Entitetene lages
        # før løkka starter, og en grense på 0 gjør at alt ser ut til å ligge
        # over den — varselsensoren slo ut på ingenting ved hver omstart.
        self.limit: float = resolve_limit(
            self.step, self.margin, dt_util.as_local(dt_util.utcnow())
        )
        self.limit_reason: str = "trinn"
        # Måler hva vakten ikke rekker å stoppe. Brukerens sikkerhetsmargin
        # er en preferanse; dette er en egenskap ved anlegget.
        self.learner = OvershootLearner()
        self.reaction_allowance: float = 0.0
        self._hour_tested_at: float | None = None
        self._hour: tuple | None = None

        # Høyeste AVSLUTTEDE time i dag. Den løpende holdes utenfor: tar man
        # den med, løfter timen sin egen grense mens den vokser, og grensen
        # slutter å være en grense.
        self.today_peak: float = 0.0
        self._peak_day: str | None = None
        self.smoothed_watts: float = 0.0
        self._listeners: list[Any] = []
        self._unsub = None
        self._unsub_import: list[Any] = []

    # -- prisplanlegging -----------------------------------------------

    def _build_tariff(self, options: dict[str, Any]) -> GridTariff | None:
        """Energileddet, om satsene er satt.

        Er begge null, er det ingenting å legge på, og planen rangerer på ren
        spotpris. Det er riktig bare så lenge leddet er lite — og det er det
        på vei til å slutte å være.
        """
        day = options.get(CONF_TARIFF_DAY, 0.0)
        night = options.get(CONF_TARIFF_NIGHT, 0.0)
        if not day and not night:
            return None
        return GridTariff(
            self.adapter,
            day_rate=day,
            night_rate=night,
            day_start_hour=int(options.get(CONF_TARIFF_DAY_START, 6)),
            day_end_hour=int(options.get(CONF_TARIFF_DAY_END, 22)),
        )

    def _build_fixed(self, options: dict[str, Any]) -> FixedPrice | None:
        """Fastprisavtalen, om en pris er satt. Null betyr spotpris."""
        price = options.get(CONF_FIXED_PRICE, 0.0)
        if not price:
            return None
        return FixedPrice(
            self.adapter,
            price=price,
            cap_kwh=options.get(CONF_FIXED_CAP, 0.0) or 0.0,
            consumption_entity=options.get(CONF_FIXED_CONSUMPTION),
        )

    def _build_scheduled_loads(self) -> list[ScheduledLoad]:
        """Lag én planlegger per last som har fått en frist.

        Fristen er det som skiller en planlagt last fra en ren kuttkandidat.
        Uten priskilde lages ingen — da ville de regnet med ukjent pris, og
        ukjent pris er med vilje satt høyt, så ingenting ville gått på.
        """
        if self.price_engine is None:
            return []

        loads: list[ScheduledLoad] = []
        for sub in self.entry.subentries.values():
            if sub.subentry_type not in LOAD_SUBENTRY_TYPES:
                continue
            data = dict(sub.data)
            entity = data.get(CONF_ENTITY, "")
            deadline = data.get(CONF_DEADLINE_ENTITY)
            if not deadline or not entity.startswith("switch."):
                # Et rom har ingen frist å rekke. Planlegging gjelder laster
                # som skal gå et antall timer, ikke holde en temperatur.
                continue
            cfg: dict[str, Any] = {
                "name": sub.title or entity,
                "switch": entity,
                "hours_needed_entity": data.get(CONF_HOURS_ENTITY, ""),
                "energy_entity": data.get(CONF_ENERGY_ENTITY),
                "deadline_entity": deadline,
                "max_price_entity": data.get(CONF_MAX_PRICE_ENTITY),
                "power_kw": data.get(CONF_POWER_KW, 0.0),
                "enabled_entity": data.get(CONF_SCHEDULE_ENABLED_ENTITY),
                "thermostat": sub.subentry_type == SUBENTRY_WATER_HEATER,
            }
            demand = self._demand_config(data)
            if demand:
                cfg["auto_calc"] = demand
            loads.append(ScheduledLoad(self.adapter, self.price_engine, cfg))
            self._planned_meters.append(
                {
                    "entity": entity,
                    "name": sub.title or entity,
                    "power_entity": data.get(CONF_POWER_ENTITY),
                    "energy_entity": data.get(CONF_ENERGY_ENTITY),
                    "power_kw": float(data.get(CONF_POWER_KW, 0.0) or 0.0),
                }
            )
        return loads

    @staticmethod
    def _demand_config(data: dict[str, Any]) -> dict[str, Any]:
        """Behovsberegningen, om den er satt opp.

        Leddene settes opp hver for seg. Vedlikeholdet er bare et gulv og
        trenger ingenting. Reserven trenger bare belegget, og virker derfor
        uten noen sensor montert — det er den vanlige veien inn. Etterslepet
        krever både SP og MV; mangler det ene, er det ingenting å regne på,
        og leddet utelates helt heller enn å gjette.

        Effekten hentes fra lastens eget anslag. Den står der allerede, og to
        steder å stille samme tall er ett for mye.
        """
        demand: dict[str, Any] = {}

        if data.get(CONF_DEMAND_MIN_HOURS):
            demand["min_hours"] = data[CONF_DEMAND_MIN_HOURS]

        if data.get(CONF_DEMAND_PERSONS):
            demand["persons_entity"] = data[CONF_DEMAND_PERSONS]
            demand["kwh_per_person"] = data.get(CONF_DEMAND_KWH_PER_PERSON, 0.0)

        if data.get(CONF_DEMAND_TARGET) and data.get(CONF_DEMAND_CURRENT):
            demand["target_entity"] = data[CONF_DEMAND_TARGET]
            demand["current_entity"] = data[CONF_DEMAND_CURRENT]
            if data.get(CONF_DEMAND_CAPACITY):
                # Ladegrad: målet og målingen er prosent av kapasiteten.
                demand["unit_type"] = "percent"
                demand["capacity"] = data[CONF_DEMAND_CAPACITY]
            else:
                demand["kwh_per_unit"] = data.get(CONF_DEMAND_KWH_PER_UNIT, 0.0)

        if demand:
            demand["power_kw"] = data.get(CONF_POWER_KW, 0.0)
        return demand

    def _submit_schedule(self, now: datetime) -> None:
        """La planleggeren melde ønskene sine for denne ticken.

        Prisene leses én gang og deles. Hver last ville ellers parset hele
        kurven for seg, og det er den samme kurven.
        """
        if not self.scheduled_loads:
            return
        all_slots = self.price_engine.get_all_slots()
        budget = self.limit if self.limit > 0 else None
        self.plan_occupied = plan_loads(
            self.scheduled_loads, now, all_slots, budget, self.reserve_at
        )
        self.plan_budget_kw = self._plan_budget(now)
        for load in self.scheduled_loads:
            load.submit(now, self.load_resolver)
        self._save_loads(now)

    def _load_state(self, now: datetime) -> dict[str, Any]:
        return {
            load.switch_entity: load.as_dict(now) for load in self.scheduled_loads
        }

    def _save_loads(self, now: datetime) -> None:
        """Lagre når noe har endret seg nok til å bety noe.

        Ikke ved hvert tikk: det ville vært en skriving til lagringskortet
        hvert tjuende sekund, for tall som står stille det meste av døgnet.
        """
        current = {
            load.switch_entity: (
                round(load.delivered_kwh, 1),
                load._delivered_for,
                load.manual_until,
            )
            for load in self.scheduled_loads
        }
        if current == self._load_saved:
            return
        self._load_saved = current
        self._load_store.async_delay_save(
            lambda: self._load_state(dt_util.now()), 30
        )

    async def async_load_loads(self) -> None:
        """Hent regnskapet fra forrige kjøring."""
        try:
            stored = await self._load_store.async_load()
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Energistyring: kunne ikke lese lastregnskapet")
            return
        if not isinstance(stored, dict):
            return
        now = dt_util.now()
        for load in self.scheduled_loads:
            load.restore(stored.get(load.switch_entity), now)

    async def async_save_loads(self) -> None:
        """Lagre med en gang. Kalles når integrasjonen lastes ut."""
        if self.scheduled_loads:
            await self._load_store.async_save(self._load_state(dt_util.now()))

    def reserve_at(self, when: datetime) -> float:
        """Det alt annet enn de planlagte lastene ventes å trekke da.

        Lært per klokketime. Før en time er lært, brukes tallet fra
        innstillingene — det er en startverdi, ikke noe å vedlikeholde.
        """
        learned = self.baseload.expected(when.hour)
        return self.plan_reserve if learned is None else learned

    def _plan_budget(self, now: datetime) -> float | None:
        """Effekten de planlagte lastene har å dele på akkurat nå.

        Grensen vakten holder timen under, minus det alt annet ventes å
        trekke. Grensen er kWh i timen, som er det samme tallet som kW i
        snitt. Uten en grense finnes det ikke noe budsjett. Tallet gjelder
        denne klokketimen; planen regner hvert intervall for seg.
        """
        if self.limit <= 0:
            return None
        return max(self.limit - self.reserve_at(now), 0.0)

    def _planned_draw(self) -> dict[str, float]:
        """Det hver planlagt last trekker nå, i kW.

        Effektsensoren når lasten har en som svarer. Ellers merkeeffekten
        mens bryteren står på — grovt, men bedre enn å la en bereder uten
        måler bli bokført som grunnforbruk.
        """
        draw: dict[str, float] = {}
        for meter in self._planned_meters:
            sensor = meter["power_entity"]
            measured = self._read_kw(sensor) if sensor else None
            if measured is None:
                state = self.hass.states.get(meter["entity"])
                on = state is not None and state.state == "on"
                measured = meter["power_kw"] if on else 0.0
            draw[meter["name"]] = measured
        return draw

    # -- hendelsene ----------------------------------------------------

    def _version(self) -> str:
        try:
            return str(async_get_loaded_integration(self.hass, DOMAIN).version or "")
        except Exception:  # noqa: BLE001 - versjonen er pynt, ikke styring
            return ""

    def _emit(self, kind: str, at: datetime, data: dict[str, Any]) -> None:
        """Lag en hendelse og send den ut.

        En feil her skal aldri nå styringa. Hendelsene forteller hva som
        skjedde; de er ikke en del av det som skjer.
        """
        try:
            event = self.events.emit(kind, at, data)
            self.hass.bus.async_fire(f"{DOMAIN}_event", event)
            if not self.event_topic:
                # Ingen mottaker er satt opp. Da er bussen eneste vei ut,
                # og det finnes ingenting å vente på.
                self.events.clear()
                return
            self._event_store.async_delay_save(lambda: self.events.pending, 30)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Energistyring: kunne ikke lage hendelsen %s", kind)

    async def async_load_events(self) -> None:
        """Hent køen fra forrige kjøring. Det som ikke ble levert da, går nå."""
        if not self.event_topic:
            return
        try:
            self.events.restore(await self._event_store.async_load())
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Energistyring: kunne ikke lese hendelseskøen")

    def _schedule_publish(self) -> None:
        if not self.event_topic or self._publishing or not self.events.pending:
            return
        self._publishing = True
        self.hass.async_create_task(self._async_publish_events())

    async def _async_publish_events(self) -> None:
        """Send køen over MQTT. Det som ikke går, blir liggende til neste gang."""
        sent: set[str] = set()
        try:
            from homeassistant.components import mqtt

            try:
                if not mqtt.is_connected(self.hass):
                    return
            except KeyError:
                # MQTT er ikke satt opp i Home Assistant.
                return
            # En bit av gangen, så en lang kø etter et brudd ikke sendes i
            # ett jafs.
            for event in self.events.pending[:200]:
                await mqtt.async_publish(
                    self.hass,
                    f"{self.event_topic}/{event['type']}",
                    json.dumps(event, ensure_ascii=False),
                    qos=1,
                    retain=False,
                )
                sent.add(event["id"])
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Energistyring: hendelsene ble ikke sendt: %s", err)
        finally:
            if sent:
                self.events.delivered(sent)
                self._event_store.async_delay_save(lambda: self.events.pending, 30)
            self._publishing = False

    def _read_number(self, entity_id: str | None) -> float | None:
        if not entity_id:
            return None
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    def _read_energy(self, entity_id: str | None) -> float | None:
        """Energimålerens stand i kWh."""
        value = self._read_number(entity_id)
        if value is None:
            return None
        unit = self.hass.states.get(entity_id).attributes.get("unit_of_measurement")
        if unit == "Wh":
            return value / 1000.0
        if unit == "MWh":
            return value * 1000.0
        return value

    def _emit_hour_closed(self, now: datetime) -> None:
        """Timen som nettopp gikk: hva den endte på, og mot hvilken grense."""
        if self._hour is None:
            return
        day, hour = self._hour
        start = datetime.combine(day, time(hour), tzinfo=now.tzinfo)
        kwh = self.energy.last_completed
        limit, reason = self._prev_limit
        tested = self._hour_tested_at
        closed = self.baseload.last_closed
        states = {}
        for entity_id in self.event_entities:
            state = self.hass.states.get(entity_id)
            states[entity_id] = None if state is None else state.state
        self._emit(
            HOUR_CLOSED,
            now,
            {
                "hour_start": utc_iso(start),
                "local_hour": hour,
                "kwh": None if kwh is None else round(kwh, 3),
                "limit_kwh": round(limit, 3),
                "limit_reason": reason,
                # Om prognosen brøt grensen i løpet av timen, og hvor mye
                # timen endte over den grensen vakten da forsøkte å holde.
                "tested": tested is not None,
                "overshoot_kwh": (
                    round(max(kwh - tested, 0.0), 3)
                    if kwh is not None and tested is not None
                    else 0.0
                ),
                "loads_kwh": self._hour_book.close(),
                "baseload_kw": (
                    round(closed[1], 3) if closed and closed[0] == hour else None
                ),
                "outdoor_c": self._read_number(self.outdoor_temp_entity),
                "states": states,
            },
        )

    @staticmethod
    def _cause(resolution: LoadResolution) -> str:
        """Hvem som bestemmer over lasten akkurat nå."""
        if resolution.vetoed:
            return "vakt"
        if PLAN_LAYER in resolution.layers:
            return "plan"
        if resolution.untouched:
            return "manuell"
        return "annet"

    def _track_runs(self, now: datetime) -> None:
        for meter in self._planned_meters:
            entity = meter["entity"]
            state = self.hass.states.get(entity)
            if state is None or state.state not in ("on", "off"):
                continue
            run = self._runs.update(
                now,
                entity,
                meter["name"],
                state.state == "on",
                self._read_energy(meter["energy_entity"]),
                meter["power_kw"],
                self._cause(self.load_resolver.resolve(entity)),
            )
            if run:
                self._emit(LOAD_RUN, now, run)

    @callback
    def _async_state_changed(self, event: Any) -> None:
        old = event.data.get("old_state")
        new = event.data.get("new_state")
        if new is None or (old is not None and old.state == new.state):
            return
        self._emit(
            STATE_CHANGED,
            dt_util.utcnow(),
            {
                "entity": event.data.get("entity_id"),
                "old": None if old is None else old.state,
                "new": new.state,
            },
        )

    def _read_kw(self, entity_id: str) -> float | None:
        state = self.hass.states.get(entity_id)
        if state is None or state.state in ("unknown", "unavailable", None):
            return None
        try:
            value = float(state.state)
        except (TypeError, ValueError):
            return None
        unit = state.attributes.get("unit_of_measurement")
        return value if unit == "kW" else value / 1000.0

    def _resolve_loads(self) -> dict[str, LoadResolution]:
        """Alle bryterlaster noen har en mening om.

        Tre kilder, fordi ingen av dem er komplett alene:

        - **Vakten** kjenner trappa si, og lastene den nettopp har sluppet.
        - **Resolveren** kjenner alt noen har et levende ønske om — en
          planlagt last trenger ikke stå i trappa i det hele tatt.
        - **Writeren** kjenner alt vi fortsatt holder. Den er den eneste som
          vet om en last ingen lenger ønsker noe for: slipper planleggeren
          den, forsvinner den fra de to første, og uten dette ble den stående
          som vi forlot den i stedet for å gis tilbake.
        """
        loads = self.guard.resolve_loads()
        for entity in (*self.load_resolver.entities, *self.load_writer.held):
            if entity not in loads:
                loads[entity] = self.load_resolver.resolve(entity)
        return loads

    # -- lifecycle -----------------------------------------------------

    @callback
    def async_start(self) -> None:
        self._unsub = async_track_time_interval(
            self.hass, self._async_tick, timedelta(seconds=self.interval)
        )
        if self.event_entities:
            self._unsub_events = async_track_state_change_event(
                self.hass, self.event_entities, self._async_state_changed
            )
        # async_track_time_interval venter et helt intervall før første kall.
        # Uten dette står entitetene på startverdier i opptil 20 sekunder
        # etter hver omstart.
        self._async_tick()

        if self.import_sources or self.grid_provider:
            self._unsub_import = [
                async_track_time_change(
                    self.hass,
                    self._async_schedule_import,
                    minute=IMPORT_MINUTE,
                    second=0,
                ),
                # Og én gang ved oppstart: det er etter nedetid hullene er.
                async_at_started(self.hass, self._async_schedule_import),
            ]

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        for unsub in self._unsub_import:
            unsub()
        self._unsub_import = []
        if self._unsub_events:
            self._unsub_events()
            self._unsub_events = None

    # -- datagrunnlaget ------------------------------------------------

    @staticmethod
    def _failure(
        name: str, role: str, now: datetime, err: Exception
    ) -> dict[str, Any]:
        return {
            "entity": name,
            "role": role,
            "at": now.isoformat(timespec="seconds"),
            "error": str(err) or type(err).__name__,
        }

    @callback
    def _async_schedule_import(self, _trigger: Any = None) -> None:
        self.entry.async_create_background_task(
            self.hass, self.async_import_sources(), "energistyring_import"
        )

    async def async_import_sources(self) -> None:
        """Hent månedens døgntopper fra kildene som er satt opp.

        Alle kildene leses før noe tas inn, og tas så inn i én omgang uten
        venting imellom. Ellers kunne sensoren rukket å publisere tilstanden
        midt i — egen måler tatt inn, nettselskapets retting ennå ikke.
        """
        async with self._import_lock:
            await self._async_import_sources()

    async def _async_import_sources(self) -> None:
        now = dt_util.as_local(dt_util.utcnow())
        readings: list[Reading] = []
        failed: list[dict[str, Any]] = []
        grid_data = None

        for source in self.import_sources:
            try:
                readings.append(await async_read_source(self.hass, source, now))
            except Exception as err:  # noqa: BLE001 - én kilde nede skal ikke stoppe den andre
                _LOGGER.exception(
                    "Energistyring: klarte ikke å lese %s", source.entity_id
                )
                failed.append(self._failure(source.entity_id, source.role, now, err))

        # Nettselskapets API leses sist, av samme grunn som sensoren derfra
        # tas inn sist: fasiten skal ha siste ord.
        if self.grid_provider:
            name = f"{PROVIDERS[self.grid_provider].name} (API)"
            try:
                reading, grid_data = await async_read_provider(
                    self.hass,
                    self.grid_provider,
                    self._grid_token,
                    self._grid_metering_point,
                    now,
                )
                readings.append(reading)
            except Exception as err:  # noqa: BLE001 - nettet kan være nede
                # Meldingen logges og publiseres slik den kom. En 401 fra
                # nettselskapet betyr ikke alltid feil token, og det er bare
                # teksten som sier hva det faktisk var.
                _LOGGER.warning("Energistyring: %s leverte ikke: %s", name, err)
                failed.append(self._failure(name, ROLE_GRID, now, err))

        taken = absorb_readings(self.tariff_peaks, readings)
        self.last_import = [
            {
                "entity": r.source.entity_id,
                "role": r.source.role,
                "at": now.isoformat(timespec="seconds"),
                "days_read": len(r.peaks),
                "days_complete": len(r.complete),
                "days_taken": taken[r.source.entity_id],
            }
            for r in readings
        ] + failed

        # Historikken lagres etter at effektleddet er tatt inn, og svikter
        # for seg: en feil her skal ikke koste grunnlaget for måneden.
        if grid_data is not None:
            try:
                history = await async_store_grid_history(
                    self.hass,
                    self.grid_provider,
                    self._grid_token,
                    self._grid_metering_point,
                    grid_data,
                    now,
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Energistyring: klarte ikke å lagre historikken: %s", err
                )
                history = {"error": str(err) or type(err).__name__}
            self.last_import[len(readings) - 1]["history"] = history
        self.refresh()

    @callback
    def refresh(self) -> None:
        """Kjør en tick nå. Brukes når trinn eller margin endres fra UI-et,
        så grensen ikke henger etter til neste intervall."""
        self._async_tick()

    @callback
    def bind(self, role: str, entity_id: str) -> None:
        """An entity announcing which id it actually got."""
        self.guard.bind_entities(**{role: entity_id})

    def add_listener(self, notify) -> Any:
        self._listeners.append(notify)

        def remove() -> None:
            if notify in self._listeners:
                self._listeners.remove(notify)

        return remove

    # -- the tick ------------------------------------------------------

    @callback
    def _async_tick(self, now: datetime | None = None) -> None:
        now = dt_util.as_local(now or dt_util.utcnow())
        try:
            self._measure(now)
            # Entities publish first, so the guard reads this tick's numbers
            # off the state machine rather than the previous tick's.
            for notify in self._listeners:
                notify()
            self.guard.update(now)
            for action in self.guard.actions:
                self._emit(GUARD_ACTION, now, action)
            self.guard.actions.clear()
            # Vakten har meldt inn eller sluppet ønsker. Nå settes resultatet.
            self.writer.apply(self.guard.resolve_targets())
            # Planleggeren melder etter vakten, slik at begge ønskene ligger
            # inne før den ene skrivingen. Rekkefølgen spiller likevel ingen
            # rolle for utfallet — nektet vinner uansett hvem som kom først.
            self._submit_schedule(now)
            self.load_writer.apply(self._resolve_loads())
            self._track_runs(now)
            self._schedule_publish()
        except Exception:  # noqa: BLE001 - a bad tick must not kill the timer
            _LOGGER.exception("Energistyring: feil i kontrolløkka")

    def _measure(self, now: datetime) -> None:
        # Grensen slik den sto forrige runde. Når timen snur, er det den
        # som gjaldt for timen som gikk.
        self._prev_limit = (self.limit, self.limit_reason)
        self.limit, self.limit_reason = self._resolve_limit(now)

        watts = self._read_power()
        if watts is None:
            # No reading: hold the last smoothed value rather than counting
            # the gap as zero consumption.
            return

        draw = self._planned_draw()
        self._hour_book.add(now, draw)
        self.baseload.sample(now, watts / 1000.0, sum(draw.values()))
        self.smoother.add(now, watts)
        self.smoothed_watts = self.smoother.mean()

        hour = (now.date(), now.hour)
        self.energy.update(now, watts)
        if self._hour is not None and hour != self._hour:
            self._emit_hour_closed(now)
            self._learn_from_completed_hour()
        self._hour = hour

        self._track_today_peak(now)
        self.tariff_peaks.update(now, self.energy.value)
        self._note_if_tested()

    def _note_if_tested(self) -> None:
        """Merk timen som prøvet første gang prognosen bryter grensen.

        Grensen som gjaldt i det øyeblikket er den vakten forsøkte å holde,
        og det er den overskytelsen måles mot.
        """
        if self.limit <= 0 or self._hour_tested_at is not None:
            return
        if self.projected > self.limit:
            self._hour_tested_at = self.limit

    def _learn_from_completed_hour(self) -> None:
        """Lær av timen som nettopp gikk, men bare hvis vakten ble prøvet."""
        if self._hour_tested_at is None or self.energy.last_completed is None:
            return
        self.learner.record(self._hour_tested_at, self.energy.last_completed)
        self._hour_tested_at = None

    def _track_today_peak(self, now: datetime) -> None:
        day = now.date().isoformat()
        if self._peak_day != day:
            self._peak_day = day
            self.today_peak = 0.0
        if self.energy.last_completed is not None:
            self.today_peak = max(self.today_peak, self.energy.last_completed)


    def _resolve_limit(self, now: datetime) -> tuple[float, str]:
        """Grensen vakten styrer mot, og hva som bestemte den.

        Fire hensyn, i tur:

        1. **Trinnet** — nettleias tak, minus det brukeren har bedt om i
           sikkerhetsmargin og det vakten har lært at den ikke rekker å stoppe.
        2. **Effektleddet** — hvor høyt dagens topp kan gå før snittet av de
           tre høyeste passerer trinnet. Strammer når måneden er tung.
        3. **Gratissonen** — under tredje tellende døgn endrer dagen ingenting
           uansett. Å styre lavere gir fra seg komfort uten å kjøpe noe.
        4. **Dagens topp** — er den allerede satt, er resten av døgnet gratis
           opp til den.
        """
        ceiling = resolve_ceiling(self.step, now)
        self.reaction_allowance = self.learner.allowance
        total = self.margin + self.reaction_allowance

        step_limit = max(ceiling - total, 0.5)

        today = now.date().isoformat()
        others = [
            peak.kwh
            for day, peak in self.tariff_peaks.as_peaks().items()
            if day != today
        ]

        cap = headroom_for_today(ceiling, others)
        if cap is None:
            limit, reason = step_limit, "trinn"
        else:
            tariff_limit = max(cap - total, MIN_LIMIT)
            limit, reason = (
                (tariff_limit, "effektledd")
                if tariff_limit < step_limit
                else (step_limit, "trinn")
            )

        # Gratissonen. Reaksjonspåslaget trekkes fra også her: treffer vi
        # tredjeplassen på nesen og sluker litt til, er den ikke gratis lenger.
        # Brukerens margin hører derimot ikke hjemme her — under grensen
        # finnes det ingen konsekvens å beskytte seg mot.
        displaced = floor_from_counted_days(others)
        if displaced is not None:
            floor = min(max(displaced - self.reaction_allowance, 0.0), ceiling)
            if floor > limit:
                limit, reason = floor, "gratissone"

        if self.today_peak > limit:
            return self.today_peak, "dagens topp"
        return limit, reason

    def _read_power(self) -> float | None:
        if not self.power_source:
            return None
        state = self.hass.states.get(self.power_source)
        if state is None or state.state in ("unknown", "unavailable", None):
            return None
        try:
            return float(state.state)
        except (TypeError, ValueError):
            return None

    # -- derived values the entities publish ---------------------------

    @property
    def energy_this_hour(self) -> float:
        return round(self.energy.value, 3)

    @property
    def hours_remaining(self) -> float:
        return self.guard.hours_remaining(dt_util.as_local(dt_util.utcnow()))

    @property
    def projected(self) -> float:
        return round(self.energy.value + (self.smoothed_watts / 1000.0) * self.hours_remaining, 2)

    @property
    def available_watts(self) -> float:
        headroom = self.limit - self.energy.value
        return round(max(headroom / max(self.hours_remaining, 1 / 60), 0.0) * 1000, 0)

    @property
    def over_limit(self) -> bool:
        """Sant når timen ligger an til å bryte grensen.

        Uten en gyldig grense felles ingen dom. Å melde «problem» fordi vi
        ennå ikke vet hva grensen er, er verre enn å tie.
        """
        if self.limit <= 0:
            return False
        return self.projected > self.limit
