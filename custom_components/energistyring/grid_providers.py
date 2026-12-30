"""Nettselskapenes egne API-er som kilde til timesforbruket.

Nettselskapets tall er fasit for effektleddet, men veien dit varierer. Noen
har en integrasjon i Home Assistant som lager en sensor med statistikk — da
holder det å peke på sensoren. Andre har bare et API, eller en integrasjon
som ikke lar seg sette opp. Denne modulen er for dem.

En leverandør er én funksjon: gitt et token og et tidsrom, lever timene som
(starttid, kWh). Alt etter det — døgntopper, ferdige døgn, hvem som får
overskrive hva — er felles og ligger i datasources.py og metering.py. Et nytt
nettselskap er derfor én ny funksjon og én linje i `PROVIDERS`.

Modulen kjenner ikke Home Assistant. HTTP-økten kommer inn utenfra.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable

_LOGGER = logging.getLogger(__name__)

PROVIDER_NONE = "none"
TIMEOUT_SECONDS = 30

# Ferske timer som ikke er kvalitetssikret holdes tilbake fra statistikken
# til de er det. Eldre enn dette tas de inn likevel: en time som aldri blir
# kvalitetssikret skal ikke stoppe historikken for godt.
HOLD_BACK_DAYS = 7

# Så langt tilbake nettselskapene lar seg spørre, og så mye de gir per kall.
# Elvia: tre år og ett år. Brukt som felles grense til en leverandør trenger
# noe annet.
MAX_HISTORY_DAYS = 3 * 365 - 1
MAX_CHUNK_DAYS = 365

Hours = list[tuple[datetime, float]]


@dataclass(frozen=True)
class GridData:
    """Det en leverandør leverte for ett tidsrom."""

    hours: Hours
    # Når kundeforholdet på målepunktet begynte. Eldre timer finnes ikke å
    # hente, og å spørre om dem gir avslag.
    available_from: datetime | None = None
    # Timene nettselskapet ikke har kvalitetssikret. De kan bli rettet senere.
    unverified: tuple[datetime, ...] = ()


def history_start(available_from: datetime | None, now: datetime) -> datetime | None:
    """Hvor langt tilbake historikken skal hentes: fra kundeforholdet
    begynte, men aldri lenger enn nettselskapet lar seg spørre.

    Uten en kjent start hentes ingen historikk. Å gjette et tidsrom er det
    som velter Home Assistants egen Elvia-integrasjon.
    """
    if available_from is None:
        return None
    if available_from.tzinfo is None:
        available_from = available_from.replace(tzinfo=now.tzinfo)
    return max(available_from, now - timedelta(days=MAX_HISTORY_DAYS))


def hold_back_from(unverified: tuple[datetime, ...], now: datetime) -> datetime | None:
    """Første ferske time som ikke er kvalitetssikret, om det finnes en."""
    limit = now - timedelta(days=HOLD_BACK_DAYS)
    fresh = [
        moment
        for moment in unverified
        if moment.tzinfo is not None and moment >= limit
    ]
    return min(fresh) if fresh else None


def chunks(start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """Del et tidsrom i biter nettselskapet godtar i ett kall."""
    pieces: list[tuple[datetime, datetime]] = []
    while start < end:
        stop = min(start + timedelta(days=MAX_CHUNK_DAYS), end)
        pieces.append((start, stop))
        start = stop
    return pieces


def statistic_rows(
    hours: Hours,
    after: datetime | None,
    running_sum: float,
    unverified_from: datetime | None = None,
) -> list[tuple[datetime, float, float]]:
    """Timer → rader til langtidsstatistikken: (start, kWh, løpende sum).

    Statistikken er en teller som bare vokser, så en rad som er skrevet kan
    ikke rettes uten å forskyve alt etter den. Derfor tas bare timer etter
    den siste som er lagret, og ingen fra og med den første nettselskapet
    ikke har kvalitetssikret — de kommer med når de er det.
    """
    by_instant: dict[datetime, float] = {}
    for start, kwh in hours:
        if start.tzinfo is None or start.minute or start.second or start.microsecond:
            continue
        by_instant[start.astimezone(timezone.utc)] = kwh

    rows: list[tuple[datetime, float, float]] = []
    for instant in sorted(by_instant):
        if after is not None and instant <= after:
            continue
        if unverified_from is not None and instant >= unverified_from:
            break
        running_sum += by_instant[instant]
        rows.append((instant, by_instant[instant], running_sum))
    return rows


class ProviderError(Exception):
    """Leverandøren svarte ikke med timer. Meldingen er ment for brukeren.

    Den skal si hva nettselskapet faktisk svarte. En avvisning fordi
    tidsrommet ligger utenfor kundeforholdet og en avvisning fordi tokenet er
    feil kommer begge som 401 fra Elvia, og bare teksten skiller dem.
    """


@dataclass(frozen=True)
class GridProvider:
    """Ett nettselskaps API."""

    key: str
    name: str
    fetch: Callable[..., Awaitable[GridData]]


# --- Elvia ---------------------------------------------------------------

ELVIA_URL = "https://elvia.azure-api.net/customer/metervalues/api/v1/metervalues"


# Det Elvia svarer når tidsrommet går lenger tilbake enn kundeforholdet. Det
# kommer som 401, samme kode som et galt token.
ELVIA_OUTSIDE_CONTRACT = "outside of customer contract"


def _elvia_point(payload: Any, metering_point: str | None) -> dict[str, Any]:
    """Målepunktet vi skal lese, fra et svar med ett innslag per målepunkt.

    Uten et oppgitt målepunkt brukes det første; har tokenet flere, sies det
    fra, for da er det ikke gitt at det første er det riktige.
    """
    points = payload.get("meteringpoints") if isinstance(payload, dict) else None
    if not isinstance(points, list) or not points:
        found = sorted(payload) if isinstance(payload, dict) else type(payload).__name__
        raise ProviderError(f"Elvia svarte uten målepunkter. Fant: {found}")

    if metering_point:
        wanted = str(metering_point).strip()
        points = [p for p in points if str(p.get("meteringPointId")) == wanted]
        if not points:
            raise ProviderError(
                f"Tokenet gir ikke tilgang til målepunkt {wanted} hos Elvia."
            )
    elif len(points) > 1:
        _LOGGER.warning(
            "Energistyring: Elvia-tokenet dekker %d målepunkter, og det første "
            "brukes (%s). Oppgi målepunkt-ID i innstillingene for å velge.",
            len(points),
            points[0].get("meteringPointId"),
        )

    return points[0]


def parse_elvia_hours(payload: Any, metering_point: str | None = None) -> Hours:
    """Elvias svar → (starttid, kWh) per time.

    Formen følger Elvias dokumentasjon for `GET api/v1/metervalues`.
    `endTime` er påkrevd per time, `startTime` er det ikke; mangler den,
    regnes starten som én time før slutten.
    """
    point = _elvia_point(payload, metering_point)
    series = (point.get("metervalue") or {}).get("timeSeries") or []
    hours: Hours = []
    for row in series:
        # Produksjon er strøm levert til nettet, og teller ikke i effektleddet.
        if not isinstance(row, dict) or row.get("production"):
            continue
        value = row.get("value")
        if value is None:
            continue
        try:
            if row.get("startTime"):
                start = datetime.fromisoformat(row["startTime"])
            else:
                start = datetime.fromisoformat(row["endTime"]) - timedelta(hours=1)
            hours.append((start, float(value)))
        except (KeyError, TypeError, ValueError):
            continue
    return hours


def parse_elvia_unverified(
    payload: Any, metering_point: str | None = None
) -> tuple[datetime, ...]:
    """Timene Elvia ikke har merket som kvalitetssikret."""
    point = _elvia_point(payload, metering_point)
    starts: list[datetime] = []
    for row in (point.get("metervalue") or {}).get("timeSeries") or []:
        if not isinstance(row, dict) or row.get("production"):
            continue
        if row.get("verified") is False:
            try:
                if row.get("startTime"):
                    starts.append(datetime.fromisoformat(row["startTime"]))
                else:
                    starts.append(
                        datetime.fromisoformat(row["endTime"]) - timedelta(hours=1)
                    )
            except (KeyError, TypeError, ValueError):
                continue
    return tuple(sorted(starts, key=lambda m: m.timestamp()))


def parse_elvia_contract_start(
    payload: Any, metering_point: str | None = None
) -> datetime | None:
    """Når kundeforholdet på målepunktet begynte, om svaret sier det."""
    contract = _elvia_point(payload, metering_point).get("customerContract") or {}
    try:
        return datetime.fromisoformat(contract["startTime"])
    except (KeyError, TypeError, ValueError):
        return None


async def _elvia_get(
    session: Any,
    token: str,
    start: datetime,
    end: datetime,
    metering_point: str | None,
) -> Any:
    """Ett kall mot MeterValue-API-et. Parameternavnene er Elvias egne."""
    params = {"StartTime": start.isoformat(), "EndTime": end.isoformat()}
    if metering_point:
        params["MeteringPointIds"] = str(metering_point).strip()

    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            async with session.get(
                ELVIA_URL,
                params=params,
                headers={"Authorization": f"Bearer {token.strip()}"},
            ) as response:
                if response.status != 200:
                    body = (await response.text())[:300].strip()
                    raise ProviderError(f"Elvia svarte {response.status}: {body}")
                return await response.json()
    except TimeoutError as err:
        raise ProviderError(
            f"Elvia svarte ikke innen {TIMEOUT_SECONDS} sekunder."
        ) from err


async def fetch_elvia(
    session: Any,
    token: str,
    start: datetime,
    end: datetime,
    metering_point: str | None = None,
) -> GridData:
    """Hent timesverdier fra Elvias MeterValue-API.

    Elvia avviser et tidsrom som begynner før kundeforholdet. Den som overtok
    måleren midt i måneden får derfor nei til «hele måneden». Da spørres det
    om den siste timen, som alltid ligger innenfor; svaret sier når
    kundeforholdet begynte, og hentingen gjentas derfra.
    """
    try:
        payload = await _elvia_get(session, token, start, end, metering_point)
    except ProviderError as err:
        if ELVIA_OUTSIDE_CONTRACT not in str(err).lower():
            raise
        probe = await _elvia_get(
            session, token, end - timedelta(hours=1), end, metering_point
        )
        contract_start = parse_elvia_contract_start(probe, metering_point)
        # Uten sone i svaret regnes tidspunktet i samme sone som forespørselen.
        if contract_start is not None and contract_start.tzinfo is None:
            contract_start = contract_start.replace(tzinfo=start.tzinfo)
        if contract_start is None or contract_start <= start:
            # Ingenting å korte inn på. Den opprinnelige avvisningen står.
            raise
        _LOGGER.info(
            "Energistyring: kundeforholdet hos Elvia begynte %s, henter derfra",
            contract_start.isoformat(),
        )
        payload = await _elvia_get(
            session, token, contract_start, end, metering_point
        )

    return GridData(
        parse_elvia_hours(payload, metering_point),
        parse_elvia_contract_start(payload, metering_point),
        parse_elvia_unverified(payload, metering_point),
    )


PROVIDERS: dict[str, GridProvider] = {
    "elvia": GridProvider("elvia", "Elvia", fetch_elvia),
}
