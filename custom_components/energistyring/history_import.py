"""Henter månedens døgntopper fra Home Assistants egen statistikk.

Sensoren for effektleddet begynner tom og bygger seg opp fra første hele time.
Men timesforbruket finnes allerede: enhver energisensor med `state_class:
total_increasing` får langtidsstatistikk, og den slettes ikke slik vanlig
historikk gjør. Da er det ingen grunn til å starte blindt.

Importen tar bare døgn som er høyere enn det som allerede står — den kan
aldri senke et grunnlag som er målt live.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .datasources import ROLE_GRID, ImportSource, Reading
from .const import DOMAIN
from .grid_providers import (
    PROVIDERS,
    GridData,
    chunks,
    history_start,
    hold_back_from,
    statistic_rows,
)
from .metering import DayPeak, complete_days, daily_peaks_from_hours

_LOGGER = logging.getLogger(__name__)


def month_bounds(now: datetime) -> tuple[datetime, datetime]:
    """Første øyeblikk i måneden, og nå. Begge i lokal tid."""
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    return start, now


def _local_hours(rows: list[dict]) -> list[tuple[datetime, float]]:
    """Statistikkrader → (lokal tid, kWh). Rader vi ikke forstår hoppes over."""
    hours: list[tuple[datetime, float]] = []

    for row in rows:
        change = row.get("change")
        if change is None:
            continue

        start = row.get("start")
        if isinstance(start, (int, float)):
            moment = dt_util.utc_from_timestamp(start)
        elif isinstance(start, datetime):
            moment = start
        else:
            continue

        hours.append((dt_util.as_local(moment), float(change)))

    return hours


async def async_import_month(
    hass: HomeAssistant,
    statistic_id: str,
    now: datetime,
    hour_offset: int = -1,
    credible_only: bool = False,
) -> tuple[dict[str, DayPeak], set[str]]:
    """Les månedens timesstatistikk.

    Returnerer døgntoppene og hvilke døgn kilden har levert ferdig. Et
    nettselskap som publiserer dagen etter har ikke dagens timer, og et
    halvferdig døgn skal ikke kunne overskrive noe.

    Recorder importeres her inne, ikke på modulnivå. Modulen lastes når
    integrasjonen settes opp, og en tung import i hendelsesløkka er noe
    nyere Home Assistant med rette klager på. Her kjører den bare når
    tjenesten faktisk kalles.
    """
    # pylint: disable=import-outside-toplevel
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.statistics import statistics_during_period

    # Hentes en time ekstra bakover, slik at forskyvningen ikke mister den
    # første timen i måneden.
    start, end = month_bounds(now)
    start = start + timedelta(hours=min(hour_offset, 0))

    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        start,
        end,
        {statistic_id},
        "hour",
        None,
        {"change"},
    )

    rows = stats.get(statistic_id) or []
    if not rows:
        _LOGGER.warning(
            "Energistyring: ingen timesstatistikk for %s i perioden %s–%s",
            statistic_id,
            start.isoformat(),
            end.isoformat(),
        )
    hours = _local_hours(rows)
    if hour_offset:
        hours = [(start + timedelta(hours=hour_offset), kwh) for start, kwh in hours]
    return daily_peaks_from_hours(hours, credible_only), complete_days(hours)


async def async_read_source(
    hass: HomeAssistant, source: ImportSource, now: datetime
) -> Reading:
    """Les én kilde med forskyvningen som hører til den."""
    # En kilde som bare kan heve har ingen til å rette seg. Da må det
    # mistenkelige holdes ute før det kommer inn, ikke merkes etterpå.
    peaks, complete = await async_import_month(
        hass,
        source.entity_id,
        now,
        source.hour_offset,
        credible_only=not source.replace,
    )
    return Reading(source, peaks, frozenset(complete))


async def async_read_provider(
    hass: HomeAssistant,
    provider_key: str,
    token: str,
    metering_point: str | None,
    now: datetime,
) -> tuple[Reading, GridData]:
    """Les månedens timer rett fra nettselskapets API.

    Samme regler som for en sensor fra nettselskapet: ingen forskyvning, og
    ferdige døgn er fasit. Bare inneværende måned hentes — det er alt
    effektleddet trenger, og en kort forespørsel holder seg innenfor
    kundeforholdet også for den som nettopp har overtatt måleren.
    """
    # pylint: disable=import-outside-toplevel
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    provider = PROVIDERS[provider_key]
    start, end = month_bounds(now)
    data = await provider.fetch(
        async_get_clientsession(hass), token, start, end, metering_point
    )
    hours = [(dt_util.as_local(moment), kwh) for moment, kwh in data.hours]
    source = ImportSource(f"{provider.name} (API)", 0, True, ROLE_GRID)
    reading = Reading(
        source, daily_peaks_from_hours(hours), frozenset(complete_days(hours))
    )
    return reading, data


def grid_statistic_id(provider_key: str) -> str:
    """ID-en timene lagres under i langtidsstatistikken."""
    return f"{DOMAIN}:{provider_key}_consumption"


async def async_store_grid_history(
    hass: HomeAssistant,
    provider_key: str,
    token: str,
    metering_point: str | None,
    month: GridData,
    now: datetime,
) -> dict[str, Any]:
    """Lagre nettselskapets timer som langtidsstatistikk.

    Vanlig historikk slettes etter ti dager; langtidsstatistikken blir
    stående, og kan brukes i grafer, i energipanelet og til å se hva som
    faktisk virket over en vinter.

    Første gang fylles alt tilbake til kundeforholdet begynte. Etterpå
    legges bare nye timer til, og månedens timer — som allerede er hentet
    til effektleddet — dekker dem uten et eget kall.
    """
    # pylint: disable=import-outside-toplevel
    from homeassistant.components.recorder import get_instance
    from homeassistant.components.recorder.models import (
        StatisticData,
        StatisticMeanType,
        StatisticMetaData,
    )
    from homeassistant.components.recorder.statistics import (
        async_add_external_statistics,
        get_last_statistics,
    )
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    provider = PROVIDERS[provider_key]
    statistic_id = grid_statistic_id(provider_key)
    month_start, _ = month_bounds(now)

    last = await get_instance(hass).async_add_executor_job(
        get_last_statistics, hass, 1, statistic_id, True, {"sum"}
    )
    last_rows = last.get(statistic_id) or []
    if last_rows:
        after = dt_util.utc_from_timestamp(last_rows[0]["start"])
        running_sum = float(last_rows[0].get("sum") or 0.0)
        fetch_from: datetime | None = after + timedelta(hours=1)
    else:
        after = None
        running_sum = 0.0
        fetch_from = history_start(month.available_from, now)

    # Det som ligger før månedens start må hentes for seg. Resten har vi.
    hours = list(month.hours)
    unverified = list(month.unverified)
    calls = 0
    if fetch_from is not None and fetch_from < month_start:
        session = async_get_clientsession(hass)
        for start, end in chunks(fetch_from, month_start):
            older = await provider.fetch(session, token, start, end, metering_point)
            calls += 1
            hours.extend(older.hours)
            unverified.extend(older.unverified)

    rows = statistic_rows(
        hours, after, running_sum, hold_back_from(tuple(unverified), now)
    )
    if rows:
        metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name=f"Forbruk fra {provider.name}",
            source=DOMAIN,
            statistic_id=statistic_id,
            unit_class="energy",
            unit_of_measurement="kWh",
        )
        async_add_external_statistics(
            hass,
            metadata,
            [StatisticData(start=start, state=kwh, sum=total) for start, kwh, total in rows],
        )

    return {
        "statistic_id": statistic_id,
        "hours_added": len(rows),
        "from": rows[0][0].isoformat() if rows else None,
        "to": rows[-1][0].isoformat() if rows else None,
        "extra_calls": calls,
    }
