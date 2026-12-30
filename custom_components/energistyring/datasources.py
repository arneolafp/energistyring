"""Datagrunnlaget: hvilke kilder integrasjonen leser, og hva som følger av dem.

Tidligere fantes energisensoren bare som et argument til tjenesten
`import_history`, sammen med `hour_offset` og `replace`. Men de to tallene er
ikke valg man tar per kall — de er egenskaper ved kilden:

- **Egen måler (HAN-porten)** bokfører timen én for sent, fordi registeret
  publiseres like etter timeskillet. Og den kan miste avlesninger, som slår to
  timer sammen til én for høy. Derfor forskyvning −1, og den får bare heve.
- **Nettselskapet** tidsstempler riktig og er fasit, også når tallet er lavere
  enn vårt. Derfor forskyvning 0, og ferdige døgn får overskrive.

Når kilden er konfigurert, følger tallene av seg selv, og integrasjonen kan
hente historikken uten at noen skriver en automasjon for det.

Modulen kjenner ikke Home Assistant, slik at reglene kan testes for seg.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .const import (
    CONF_GRID_ENERGY,
    CONF_GRID_PROVIDER,
    CONF_GRID_TOKEN,
    CONF_METER_ENERGY,
    SETTINGS_SECTIONS,
)
from .grid_providers import PROVIDER_NONE
from .metering import DayPeak, MonthlyPeaks

ROLE_METER = "egen måler"
ROLE_GRID = "nettselskapet"


@dataclass(frozen=True)
class ImportSource:
    """Én energisensor med timesstatistikk, og reglene som gjelder for den."""

    entity_id: str
    hour_offset: int
    replace: bool
    role: str


@dataclass(frozen=True)
class Reading:
    """Det én kilde leverte: døgntoppene, og hvilke døgn den er ferdig med."""

    source: ImportSource
    peaks: dict[str, DayPeak]
    complete: frozenset[str] = frozenset()


def import_sources(options: dict[str, Any]) -> tuple[ImportSource, ...]:
    """Kildene som er satt opp, i den rekkefølgen de skal tas inn.

    Egen måler først, nettselskapet sist. Rekkefølgen er ikke kosmetisk: egen
    måler får bare heve, og ville løftet et døgn nettselskapet nettopp hadde
    rettet ned. Sist inn får siste ord.
    """
    sources: list[ImportSource] = []
    if options.get(CONF_METER_ENERGY):
        sources.append(
            ImportSource(options[CONF_METER_ENERGY], -1, False, ROLE_METER)
        )
    if options.get(CONF_GRID_ENERGY):
        sources.append(ImportSource(options[CONF_GRID_ENERGY], 0, True, ROLE_GRID))
    return tuple(sources)


def absorb_readings(peaks: MonthlyPeaks, readings: list[Reading]) -> dict[str, int]:
    """Ta inn alle kildene i én omgang. Returnerer antall døgn tatt per kilde.

    Overskriving gjelder bare døgn kilden er ferdig med. Resten tas inn
    forsiktig, så et halvferdig døgn ikke senker en riktig målt topp.
    """
    taken: dict[str, int] = {}
    for reading in readings:
        whole = {d: p for d, p in reading.peaks.items() if d in reading.complete}
        partial = {d: p for d, p in reading.peaks.items() if d not in reading.complete}
        count = peaks.absorb(whole, replace=reading.source.replace)
        count += peaks.absorb(partial)
        taken[reading.source.entity_id] = count
    return taken


def flatten_sections(user_input: dict[str, Any]) -> dict[str, Any]:
    """Skjemaets seksjoner → den flate formen innstillingene lagres i.

    Seksjonene er en egenskap ved skjemaet, ikke ved dataene. Lagres svaret
    nestet, må hver eneste leser vite hvilken seksjon et felt bor i, og
    oppføringer lagret før seksjonene fantes ville sluttet å virke.
    """
    flat: dict[str, Any] = {}
    for key, value in user_input.items():
        if key in SETTINGS_SECTIONS and isinstance(value, dict):
            flat.update(value)
        else:
            flat[key] = value
    return flat


def split_token(
    flat: dict[str, Any], stored: str | None
) -> tuple[dict[str, Any], str | None]:
    """Skill tokenet fra innstillingene. Returnerer (innstillinger, token).

    Tokenet lagres for seg, og skjemaet viser det aldri tilbake. Et tomt
    felt betyr derfor «behold det som er lagret», ikke «slett». Å velge bort
    nettselskapet er måten å slette det på.
    """
    options = {key: value for key, value in flat.items() if key != CONF_GRID_TOKEN}
    if options.get(CONF_GRID_PROVIDER, PROVIDER_NONE) == PROVIDER_NONE:
        return options, None
    entered = str(flat.get(CONF_GRID_TOKEN) or "").strip()
    return options, entered or stored
