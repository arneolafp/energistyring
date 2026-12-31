"""Grunnforbruket: det hytta trekker utenom de planlagte lastene.

Planleggeren deler effekt mellom lastene den selv styrer. Hvor mye det er
å dele på, avhenger av hva alt annet trekker i samme time — romvarme,
matlaging, lys. Det tallet skal ingen sitte og stille på. Det læres her,
av målingene, én klokketime av gangen.

**De planlagte lastenes eget forbruk trekkes fra før noe læres.** Ellers
ville berederen som går kl. 04 hver natt bli en del av «grunnforbruket»
kl. 04, planen ville flyttet den derfra, og profilen ville fulgt etter.

Modulen er fri for Home Assistant-importer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

# Lengste avstand mellom to målinger som fortsatt regnes som sammenhengende.
# Lengre enn dette er et hull, og et hull er ikke forbruk.
MAX_GAP_SECONDS = 180.0
# Så stor del av timen må være målt før den får lære profilen noe.
MIN_COVERAGE = 0.75
# Vekten den nyeste timen får. 0,3 betyr at tre–fire døgn dominerer:
# raskt nok til å følge at hytta går fra tom til bebodd, tregt nok til at
# én middag ikke flytter profilen alene.
ALPHA = 0.3


class BaseloadProfile:
    """Lært snittforbruk utenom planlagte laster, per klokketime."""

    def __init__(self, alpha: float = ALPHA) -> None:
        self.alpha = alpha
        self._kw: list[float | None] = [None] * 24
        self._count: list[int] = [0] * 24
        self._hour: tuple | None = None
        self._last: datetime | None = None
        self._energy = 0.0  # kWh utenom planlagte laster, i timen som løper
        self._covered = 0.0  # sekunder av timen som faktisk er målt
        # Timen som sist ble avsluttet: (klokketime, kW). None når den ikke
        # var målt nok til å telle.
        self.last_closed: tuple[int, float] | None = None

    # -- måling ----------------------------------------------------------

    def sample(self, now: datetime, total_kw: float, planned_kw: float) -> None:
        """Meld inn én måling. Timen bokføres når klokka går over i neste."""
        hour = (now.date(), now.hour)
        if self._hour is not None and hour != self._hour:
            self._close()
        if self._hour != hour:
            self._hour = hour
            self._last = None

        if self._last is not None:
            dt = (now - self._last).total_seconds()
            if 0 < dt <= MAX_GAP_SECONDS:
                rest = max(total_kw - planned_kw, 0.0)
                self._energy += rest * dt / 3600.0
                self._covered += dt
        self._last = now

    def _close(self) -> None:
        self.last_closed = None
        if self._hour is not None and self._covered >= MIN_COVERAGE * 3600.0:
            mean = self._energy / (self._covered / 3600.0)
            self.record(self._hour[1], mean)
            self.last_closed = (self._hour[1], mean)
        self._energy = 0.0
        self._covered = 0.0

    def record(self, hour: int, kw: float) -> None:
        """Bokfør snittet for én avsluttet klokketime."""
        old = self._kw[hour]
        self._kw[hour] = kw if old is None else old + self.alpha * (kw - old)
        self._count[hour] += 1

    # -- avlesning -------------------------------------------------------

    def expected(self, hour: int) -> float | None:
        """Ventet grunnforbruk i kW denne klokketimen. None før den er lært."""
        return self._kw[hour % 24]

    @property
    def learned_hours(self) -> int:
        return sum(1 for v in self._kw if v is not None)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kw": [None if v is None else round(v, 3) for v in self._kw],
            "count": list(self._count),
        }

    def restore(self, data: Any) -> None:
        """Ta inn en lagret profil. Alt som ikke ser riktig ut, forkastes."""
        if not isinstance(data, dict):
            return
        kw, count = data.get("kw"), data.get("count")
        if not isinstance(kw, list) or len(kw) != 24:
            return
        if not isinstance(count, list) or len(count) != 24:
            count = [1 if v is not None else 0 for v in kw]
        for hour in range(24):
            value = kw[hour]
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                self._kw[hour] = float(value)
                c = count[hour]
                self._count[hour] = max(int(c), 1) if isinstance(c, (int, float)) else 1
