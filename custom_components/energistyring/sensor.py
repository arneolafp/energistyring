"""Sensorene energistyringa måler, regner og rapporterer med."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .entity import EnergistyringEntity

from .const import (
    CONF_ENABLED,
    CONF_ENTITY,
    CONF_EXTERNAL_SETPOINT,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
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
)
from .load_types import LOAD_SUBENTRY_TYPES
from .metering import capacity_position


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [
            LadderSensor(coordinator, entry),
            LimitSensor(coordinator),
            SmoothedPowerSensor(coordinator),
            HourEnergySensor(coordinator),
            ProjectionSensor(coordinator),
            AvailableSensor(coordinator),
            MonthPeakSensor(coordinator),
            TariffPeakSensor(coordinator),
            StatusSensor(coordinator),
        ]
    )

    # Bare når det finnes priser å planlegge mot. Uten kilde ville sensoren
    # vært en tom rad som later som den betyr noe.
    if coordinator.price_engine is not None:
        async_add_entities(
            [SchedulePlanSensor(coordinator), BaseloadSensor(coordinator)]
        )


class LadderSensor(EnergistyringEntity, SensorEntity):
    """Én sensor som bærer hele trappa i attributtene sine."""

    _attr_name = "Energistyring trapp"
    _attr_icon = "mdi:format-list-numbered"
    guard_role = "ladder"

    def __init__(self, coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, "ladder")
        self._entry = entry

    def _loads(self) -> list[dict[str, Any]]:
        """Alle konfigurerte laster, uansett om de er aktivert."""
        return [
            dict(sub.data)
            for sub in self._entry.subentries.values()
            if sub.subentry_type in LOAD_SUBENTRY_TYPES
        ]

    @property
    def native_value(self) -> int:
        return len(self.stages)

    @property
    def stages(self) -> list[dict[str, Any]]:
        """Bygg trappa: grupper på (prioritet, type), lavest prioritet kuttes først.

        Laster som deler prioritet kuttes som ett trinn. Deaktiverte laster
        hoppes over helt — de finnes ikke for vakten.
        """
        groups: dict[tuple[int, str], dict[str, Any]] = {}

        for load in self._loads():
            if not load.get(CONF_ENABLED, True):
                continue
            entity_id = load.get(CONF_ENTITY)
            if not entity_id:
                continue

            kind = "climate" if entity_id.startswith("climate.") else "switch"
            # Ved lik prioritet kuttes brytere først. En lader eller en
            # bereder koster ingen komfort å slå av; et rom blir kaldt.
            # Uten dette avgjorde alfabetisk rekkefølge på typenavnet, og
            # «climate» kom før «switch» — stikk i strid med hensikten.
            key = (int(load.get(CONF_PRIORITY, DEFAULT_PRIORITY)), 0 if kind == "switch" else 1)

            stage = groups.setdefault(
                key,
                {
                    "name": "",
                    "type": kind,
                    "priority": key[0],
                    "entities": [],
                    "power_entities": [],
                    "power_kw": 0.0,
                    "setpoints": {},
                    # Tryggeste valg når laster med ulike grenser slås sammen:
                    # minste senking og høyeste minimumstemperatur vinner.
                    "reduce_degrees": None,
                    "min_temp": None,
                    # Temperaturkilden er per entitet, men vakten leser MV
                    # fra det første trinnet uansett. Første ikke-tomme
                    # vinner, slik at en gruppe arver kilden til lasten som
                    # faktisk har en.
                    "temp_entity": None,
                    # Her vinner `any`: holder én last i gruppa settpunktet
                    # sitt fra en annen regulator, må hele trinnet kuttes
                    # med `av` — en settpunktskriving ville startet en
                    # skrivekrig på nettopp den lasten.
                    "external_setpoint": False,
                },
            )

            stage["entities"].append(entity_id)
            stage["power_kw"] += float(load.get(CONF_POWER_KW, DEFAULT_POWER_KW))

            if power_entity := load.get(CONF_POWER_ENTITY):
                stage["power_entities"].append(power_entity)

            if kind == "climate":
                if setpoint := load.get(CONF_SETPOINT_ENTITY):
                    stage["setpoints"][entity_id] = setpoint

                reduce_by = float(load.get(CONF_REDUCE_DEGREES, DEFAULT_REDUCE_DEGREES))
                current = stage["reduce_degrees"]
                stage["reduce_degrees"] = reduce_by if current is None else min(current, reduce_by)

                floor = float(load.get(CONF_MIN_TEMP, DEFAULT_MIN_TEMP))
                current = stage["min_temp"]
                stage["min_temp"] = floor if current is None else max(current, floor)

                if stage["temp_entity"] is None:
                    stage["temp_entity"] = load.get(CONF_TEMP_ENTITY) or None
                if load.get(CONF_EXTERNAL_SETPOINT):
                    stage["external_setpoint"] = True

        ordered = [groups[key] for key in sorted(groups)]
        for stage in ordered:
            stage["name"] = self._name_for(stage)
            if stage["reduce_degrees"] is None:
                stage["reduce_degrees"] = DEFAULT_REDUCE_DEGREES
            if stage["min_temp"] is None:
                stage["min_temp"] = DEFAULT_MIN_TEMP
        return ordered

    def _name_for(self, stage: dict[str, Any]) -> str:
        names = []
        for entity_id in stage["entities"]:
            state = self.hass.states.get(entity_id)
            names.append(state.name if state else entity_id)
        if len(names) <= 2:
            return " + ".join(names)
        return f"{names[0]} +{len(names) - 1}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        all_loads = self._loads()
        return {
            "stages": self.stages,
            "loads_total": len(all_loads),
            "loads_disabled": sum(1 for load in all_loads if not load.get(CONF_ENABLED, True)),
        }


class SchedulePlanSensor(EnergistyringEntity, SensorEntity):
    """Hva prisplanleggeren har bestemt, og hva som faktisk ble utfallet.

    De to er ikke det samme, og det er hele grunnen til at sensoren finnes.
    Planen kan si «VVB skal gå nå», mens effektvakta nekter fordi timen
    ligger an til å sprenge trinnet. Uten å se begge, ser det ut som
    planleggeren ikke virker.

    Tilstanden er antall laster planen vil ha i gang akkurat nå. Attributtet
    `loads` sier per last hva planen ville, hva som ble svaret, og hvorfor.
    """

    _attr_name = "Energistyring plan"
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "schedule")

    def _rows(self) -> list[dict[str, Any]]:
        now = dt_util.as_local(dt_util.utcnow())
        resolver = self.coordinator.load_resolver
        rows: list[dict[str, Any]] = []

        for load in self.coordinator.scheduled_loads:
            status = load.get_status()
            # Hva planen vil, uavhengig av om den får viljen sin.
            planned = load.should_be_on(now) if status["enabled"] else False
            answer = resolver.resolve(load.switch_entity)
            rows.append(
                {
                    **status,
                    "entity": load.switch_entity,
                    "planned_now": planned,
                    # Utfallet etter at alle lag har meldt seg.
                    "desired_now": answer.desired,
                    "explanation": answer.explanation,
                    # Sant når planen ville ha lasten på, men noe nektet.
                    "overruled": planned and not answer.desired,
                }
            )
        return rows

    @property
    def native_value(self) -> int:
        return sum(1 for row in self._rows() if row["planned_now"])

    @property
    def icon(self) -> str:
        rows = self._rows()
        if any(row["overruled"] for row in rows):
            return "mdi:calendar-remove"
        if any(row["planned_now"] for row in rows):
            return "mdi:calendar-check"
        return "mdi:calendar-clock"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        rows = self._rows()
        engine = self.coordinator.price_engine

        # Nærmeste vindu som ennå ikke har begynt, på tvers av lastene. Det
        # er svaret på «når går den i natt?», som er spørsmålet folk faktisk
        # stiller en planlegger.
        now_dt = dt_util.as_local(dt_util.utcnow())
        now = now_dt.isoformat()
        kommende = sorted(
            (w["start"], row["name"], w["label"])
            for row in rows
            for w in row.get("windows", [])
            if w["start"] > now
        )

        attrs: dict[str, Any] = {
            "loads": rows,
            "overruled": [row["name"] for row in rows if row["overruled"]],
        }
        if engine is not None:
            # Totalprisen er den planen rangerer etter; spotprisen vises
            # ved siden av, så forskjellen er til å se.
            attrs["price_now"] = engine.total_price_at(now_dt)
            attrs["spot_now"] = engine.current_price
            # Sann når en fastprisavtale bestemmer prisen, og planen derfor
            # fyller ledig effekt i stedet for å jakte på billige kvarter.
            attrs["fixed_price"] = engine.fixed_active
            attrs["tomorrow_available"] = engine.tomorrow_available
        # Effektbudsjettet for timen som løper, og den høyeste samlede
        # planlagte effekten i noe intervall. Budsjettet varierer med
        # klokketimen, etter det lærte grunnforbruket.
        budget = getattr(self.coordinator, "plan_budget_kw", None)
        occupied = getattr(self.coordinator, "plan_occupied", {}) or {}
        attrs["budget_kw"] = round(budget, 2) if budget is not None else None
        attrs["peak_planned_kw"] = round(max(occupied.values()), 2) if occupied else 0.0
        if kommende:
            start, name, label = kommende[0]
            attrs["next_start"] = start
            attrs["next_load"] = name
            attrs["next_window"] = label
        return attrs


class LimitSensor(EnergistyringEntity, SensorEntity):
    """Grensen vakten styrer mot: valgt trinn minus sikkerhetsmargin."""

    _attr_name = "Energistyring grense"
    _attr_icon = "mdi:speedometer"
    _attr_native_unit_of_measurement = "kWh"
    guard_role = "limit"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "limit")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.limit, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {
            "step": self.coordinator.step,
            "safety_margin": self.coordinator.margin,
            "reaction_allowance": round(self.coordinator.reaction_allowance, 3),
            "determined_by": self.coordinator.limit_reason,
            "measured_overshoots": self.coordinator.learner.samples,
        }


class SmoothedPowerSensor(EnergistyringEntity, SensorEntity):
    """Glattet øyeblikkseffekt, så et kort rykk ikke leses som en trend."""

    _attr_name = "Energistyring glattet"
    _attr_icon = "mdi:chart-bell-curve"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT
    guard_role = "power"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "smoothed")

    @property
    def native_value(self) -> float:
        return round(self.coordinator.smoothed_watts, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"sample_count": self.coordinator.smoother.sample_count}


class HourEnergySensor(EnergistyringEntity, SensorEntity, RestoreEntity):
    """Forbruk hittil i inneværende klokketime."""

    _attr_name = "Energistyring denne timen"
    _attr_icon = "mdi:counter"
    _attr_native_unit_of_measurement = "kWh"
    _attr_device_class = SensorDeviceClass.ENERGY
    guard_role = "energy"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "hour_energy")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        # Carry the hour across a restart, so a reboot at :55 does not hand
        # the guard a near-empty hour and let it green-light everything.
        last = await self.async_get_last_state()
        if last is None or last.state in ("unknown", "unavailable"):
            return
        try:
            value = float(last.state)
        except (TypeError, ValueError):
            return
        now = dt_util.as_local(dt_util.utcnow())
        if last.last_updated is not None:
            restored_at = dt_util.as_local(last.last_updated)
            if (restored_at.hour, restored_at.date()) != (now.hour, now.date()):
                return  # from an earlier hour; that reading is spent
        self.coordinator.energy.seed(value, now)

    @property
    def native_value(self) -> float:
        return self.coordinator.energy_this_hour


class ProjectionSensor(EnergistyringEntity, SensorEntity):
    """Hvor timen havner hvis forbruket fortsetter som nå."""

    _attr_name = "Energistyring prognose"
    _attr_icon = "mdi:chart-timeline-variant"
    _attr_native_unit_of_measurement = "kWh"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "projection")

    @property
    def native_value(self) -> float:
        return self.coordinator.projected

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return {"minutes_remaining": round(self.coordinator.hours_remaining * 60)}


class AvailableSensor(EnergistyringEntity, SensorEntity):
    """Hvor mye vi kan trekke resten av timen og fortsatt holde grensen."""

    _attr_name = "Energistyring tilgjengelig"
    _attr_icon = "mdi:flash-outline"
    _attr_native_unit_of_measurement = "W"
    _attr_device_class = SensorDeviceClass.POWER

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "available")

    @property
    def native_value(self) -> float:
        return self.coordinator.available_watts


class StatusSensor(EnergistyringEntity, SensorEntity):
    """Antall kuttede trinn, med vaktens fulle status i attributtene."""

    _attr_name = "Energistyring status"

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "status")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(
            self.coordinator.adapter.add_status_listener(self.async_write_ha_state)
        )

    @property
    def native_value(self) -> int:
        try:
            return int(self.coordinator.adapter.status.get("state", 0))
        except (TypeError, ValueError):
            return 0

    @property
    def icon(self) -> str:
        return "mdi:transmission-tower-off" if self.native_value else "mdi:transmission-tower"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs = dict(self.coordinator.adapter.status.get("attributes", {}))
        # Hendelsene: hvor mange som er laget, og hvor mange som venter på
        # å bli sendt. En kø som bare vokser betyr at mottakeren er borte.
        events = self.coordinator.events
        last = events.last
        attrs["events"] = {
            "topic": self.coordinator.event_topic or None,
            "emitted": events.emitted,
            "pending": len(events.pending),
            "dropped": events.dropped,
            "last_type": None if last is None else last["type"],
            "last_ts": None if last is None else last["ts"],
        }
        return attrs


class MonthPeakSensor(EnergistyringEntity, SensorEntity):
    """Månedens høyeste enkelttime.

    Utledes av de samme døgnverdiene som effektleddet, ikke av en egen
    teller. Da kan de to ikke lenger motsi hverandre — og det gjorde de:
    historikkimporten fylte effektleddet, mens denne bare kjente det den
    selv hadde målt siden forrige omstart.

    Merk at dette ikke er tallet du faktureres for. Nettleia bruker snittet
    av de tre høyeste på ulike døgn; dette er den verste enkelttimen, og en
    konservativ pekepinn.
    """

    _attr_name = "Energistyring maks denne maneden"
    _attr_icon = "mdi:chart-bar"
    _attr_native_unit_of_measurement = "kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "month_peak")

    @property
    def native_value(self) -> float | None:
        highest = self.coordinator.tariff_peaks.highest()
        return None if highest is None else round(highest[1].kwh, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        highest = self.coordinator.tariff_peaks.highest()
        if highest is None:
            return {}
        day, peak = highest
        return {
            "date": day,
            "period": peak.period if peak.hour >= 0 else "ukjent",
            "suspect": peak.suspect,
        }


class BaseloadSensor(EnergistyringEntity, SensorEntity, RestoreEntity):
    """Lært forbruk utenom de planlagte lastene, for timen som løper.

    Profilen for hele døgnet ligger i attributtene, og det er derfra den
    hentes tilbake etter en omstart. Uten det måtte hver omstart lære
    døgnet på nytt.
    """

    _attr_name = "Energistyring grunnforbruk"
    _attr_icon = "mdi:home-lightning-bolt-outline"
    _attr_native_unit_of_measurement = "kW"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "baseload")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is not None:
            self.coordinator.baseload.restore(last.attributes.get("profile"))

    @property
    def native_value(self) -> float | None:
        now = dt_util.as_local(dt_util.utcnow())
        value = self.coordinator.baseload.expected(now.hour)
        return None if value is None else round(value, 2)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        profile = self.coordinator.baseload
        return {
            "profile": profile.as_dict(),
            "learned_hours": profile.learned_hours,
            # Brukes for timer som ennå ikke er lært.
            "fallback_kw": self.coordinator.plan_reserve,
        }


class TariffPeakSensor(EnergistyringEntity, SensorEntity, RestoreEntity):
    """Snittet av de tre høyeste timene på tre ulike døgn denne måneden.

    Dette er grunnlaget nettleias effektledd prises ut fra — ikke den enkelte
    høyeste timen. Døgnregelen betyr at tre dyre timer samme kveld teller som
    én topp, ikke tre.

    state_class er measurement uten device_class: HA tillater ikke energy
    sammen med measurement, og uten state_class lagres ingen langtidsstatistikk.
    """

    _attr_name = "Energistyring effektledd"
    _attr_icon = "mdi:chart-box-outline"
    _attr_native_unit_of_measurement = "kWh"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 2

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "tariff_peak")

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        if last is None:
            return
        days = last.attributes.get("day")
        if isinstance(days, dict):
            # restore() forkaster døgn fra forrige måned selv, så en omstart
            # den 1. drar ikke forrige måneds topper inn i denne regningen.
            self.coordinator.tariff_peaks.restore(
                days, dt_util.as_local(dt_util.utcnow())
            )

    @property
    def native_value(self) -> float | None:
        average = self.coordinator.tariff_peaks.average()
        return None if average is None else round(average, 3)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        peaks = self.coordinator.tariff_peaks
        return {
            "counting_days": [
                {
                    "date": day,
                    "time": peak.hour,
                    "period": peak.period if peak.hour >= 0 else "ukjent",
                    "kwh": round(peak.kwh, 3),
                    "suspect": peak.suspect,
                    "locked": peak.locked,
                }
                for day, peak in peaks.top_days()
            ],
            "suspect_days": [
                day for day, peak in peaks.top_days() if peak.suspect
            ],
            "day_count": peaks.days_counted,
            # Trinnet snittet ligger på nå, og prisen på det neste. Tomt
            # til fastleddets trinn er lagt inn under Nettleie.
            "capacity": capacity_position(
                self.coordinator.capacity_steps, peaks.average()
            ),
            "capacity_steps": [
                {"upper_kwh": upper, "kr_month": cost}
                for upper, cost in self.coordinator.capacity_steps
            ],
            "day": peaks.as_dict(),
            # Hva kildene under Datagrunnlag leverte sist. Tom liste betyr
            # at ingen er satt opp, eller at første henting ikke har gått.
            "sources": self.coordinator.last_import,
        }
