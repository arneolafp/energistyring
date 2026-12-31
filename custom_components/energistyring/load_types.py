"""Lasttypene: hva som skiller en termostat, en bereder, en lader og en bryter.

Fram til 1.8 fantes én type, «last», og skjemaet spurte seg fram: velg
entitet, og er det varme, kommer et steg til. Alle brytere fikk de samme
feltene, så en bereder kunne få et pristak og en ovn bli spurt om personer.

Typen sier nå hvilke felter som finnes. Det er oppsettet som deles —
styringen leser fortsatt de samme nøklene, og bryr seg ikke om typen.

Modulen er fri for Home Assistant, så reglene kan testes for seg.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_DEADLINE_ENTITY,
    CONF_DEMAND_CAPACITY,
    CONF_DEMAND_CURRENT,
    CONF_DEMAND_KWH_PER_PERSON,
    CONF_DEMAND_KWH_PER_UNIT,
    CONF_DEMAND_MIN_HOURS,
    CONF_DEMAND_PERSONS,
    CONF_DEMAND_TARGET,
    CONF_ENABLED,
    CONF_ENERGY_ENTITY,
    CONF_ENTITY,
    CONF_EXTERNAL_SETPOINT,
    CONF_HOURS_ENTITY,
    CONF_MAX_PRICE_ENTITY,
    CONF_MIN_TEMP,
    CONF_POWER_ENTITY,
    CONF_POWER_KW,
    CONF_PRIORITY,
    CONF_REDUCE_DEGREES,
    CONF_SCHEDULE_ENABLED_ENTITY,
    CONF_SETPOINT_ENTITY,
    CONF_TEMP_ENTITY,
    SUBENTRY_LOAD,
)

SUBENTRY_THERMOSTAT = "thermostat"
SUBENTRY_WATER_HEATER = "water_heater"
SUBENTRY_CHARGER = "charger"
SUBENTRY_SWITCH = "switch"

# Rekkefølgen er den knappene får i grensesnittet.
LOAD_TYPES: tuple[str, ...] = (
    SUBENTRY_THERMOSTAT,
    SUBENTRY_WATER_HEATER,
    SUBENTRY_CHARGER,
    SUBENTRY_SWITCH,
)

# Alt styringen skal regne som en last. Den gamle typen er med: lar en
# oppføring seg ikke flytte, skal den fortsatt kuttes og planlegges.
LOAD_SUBENTRY_TYPES: frozenset[str] = frozenset({*LOAD_TYPES, SUBENTRY_LOAD})

COMMON_FIELDS: tuple[str, ...] = (
    CONF_ENTITY,
    CONF_PRIORITY,
    CONF_ENABLED,
    CONF_POWER_KW,
    CONF_POWER_ENTITY,
)

CLIMATE_FIELDS: tuple[str, ...] = (
    CONF_SETPOINT_ENTITY,
    CONF_REDUCE_DEGREES,
    CONF_MIN_TEMP,
    CONF_TEMP_ENTITY,
    CONF_EXTERNAL_SETPOINT,
)

PLAN_FIELDS: tuple[str, ...] = (
    CONF_DEADLINE_ENTITY,
    CONF_HOURS_ENTITY,
    CONF_ENERGY_ENTITY,
    CONF_SCHEDULE_ENABLED_ENTITY,
)

DEMAND_FIELDS: tuple[str, ...] = (
    CONF_DEMAND_MIN_HOURS,
    CONF_DEMAND_PERSONS,
    CONF_DEMAND_KWH_PER_PERSON,
    CONF_DEMAND_TARGET,
    CONF_DEMAND_CURRENT,
    CONF_DEMAND_KWH_PER_UNIT,
)

# Feltene utover de felles, per type, i den rekkefølgen skjemaet viser dem.
#
# Berederen har ikke pristak, og det er med vilje. Et tak og en frist er to
# ordrer som kan motsi hverandre, og taket vinner: i en dyr periode kan
# berederen da bli stående kald i ukevis.
TYPE_FIELDS: dict[str, tuple[str, ...]] = {
    SUBENTRY_THERMOSTAT: CLIMATE_FIELDS,
    SUBENTRY_WATER_HEATER: (*PLAN_FIELDS, *DEMAND_FIELDS),
    # Laderen regner behovet av ladegraden: ønsket minus målt, ganger
    # batteriets kapasitet. Uten de tre feltene gjelder «Timer som trengs».
    SUBENTRY_CHARGER: (
        CONF_DEADLINE_ENTITY,
        CONF_HOURS_ENTITY,
        CONF_ENERGY_ENTITY,
        CONF_DEMAND_TARGET,
        CONF_DEMAND_CURRENT,
        CONF_DEMAND_CAPACITY,
        CONF_MAX_PRICE_ENTITY,
        CONF_SCHEDULE_ENABLED_ENTITY,
    ),
    SUBENTRY_SWITCH: (
        CONF_DEADLINE_ENTITY,
        CONF_HOURS_ENTITY,
        CONF_ENERGY_ENTITY,
        CONF_MAX_PRICE_ENTITY,
        CONF_SCHEDULE_ENABLED_ENTITY,
    ),
}

# Hvilken entitet typen styrer. Velgeren i skjemaet viser bare disse.
TYPE_DOMAIN: dict[str, str] = {
    SUBENTRY_THERMOSTAT: "climate",
    SUBENTRY_WATER_HEATER: "switch",
    SUBENTRY_CHARGER: "switch",
    SUBENTRY_SWITCH: "switch",
}

# En lader er en bryter som alle andre, og kan bare kjennes på navnet.
CHARGER_WORDS: tuple[str, ...] = (
    "lader",
    "lading",
    "elbil",
    "charger",
    "charging",
    "easee",
    "zaptec",
    "wallbox",
)


def allowed_fields(load_type: str) -> tuple[str, ...]:
    """Alle feltene typen har, felles først."""
    return (*COMMON_FIELDS, *TYPE_FIELDS[load_type])


def classify(data: Mapping[str, Any], title: str = "") -> str:
    """Hvilken type en gammel «last» egentlig er.

    Klimaentitet er termostat. En bryter med behovsfelter er en bereder:
    personer, vedlikehold og tankmål finnes ikke for noe annet. En lader
    kjennes bare på navnet. Resten er bryter, som har de samme feltene som
    laderen, så en lader som ikke kjennes igjen mister ingenting.
    """
    entity = str(data.get(CONF_ENTITY, ""))
    if entity.startswith("climate."):
        return SUBENTRY_THERMOSTAT
    if data.get(CONF_DEMAND_CAPACITY):
        # Bare et batteri har kapasitet. Sjekkes før behovsfeltene, som
        # laderen deler to av med berederen.
        return SUBENTRY_CHARGER
    if any(data.get(key) for key in DEMAND_FIELDS):
        return SUBENTRY_WATER_HEATER
    name = f"{entity} {title}".lower()
    if any(word in name for word in CHARGER_WORDS):
        return SUBENTRY_CHARGER
    return SUBENTRY_SWITCH


def clean_for_type(load_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
    """Behold bare feltene typen har, og dropp de tomme.

    Det er dette som gjør inndelingen til mer enn pynt: en bereder som har
    fått et pristak i det gamle skjemaet, mister det her.
    """
    allowed = allowed_fields(load_type)
    return {
        key: data[key]
        for key in allowed
        if key in data and data[key] not in (None, "")
    }


def dropped_fields(load_type: str, data: Mapping[str, Any]) -> list[str]:
    """Feltene som hadde en verdi, men som typen ikke har. Til loggen."""
    allowed = set(allowed_fields(load_type))
    return sorted(
        key for key, value in data.items()
        if key not in allowed and value not in (None, "")
    )
