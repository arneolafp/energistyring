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
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

_LOGGER = logging.getLogger(__name__)

PROVIDER_NONE = "none"
TIMEOUT_SECONDS = 30

Hours = list[tuple[datetime, float]]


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
    fetch: Callable[..., Awaitable[Hours]]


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
) -> Hours:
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

    return parse_elvia_hours(payload, metering_point)


PROVIDERS: dict[str, GridProvider] = {
    "elvia": GridProvider("elvia", "Elvia", fetch_elvia),
}
