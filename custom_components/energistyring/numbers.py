"""Tall som enten står i oppsettet eller i en hjelper.

Kalibrering — kWh per grad, kWh per person, satsen i nettleia — er anslag
som skal justeres mot virkeligheten. Står de i konfigurasjonsflyten, må man
inn i et skjema for å røre dem. Står de i en hjelper, kan de skrus fra et
dashbord, og det er forskjellen på et tall som holdes oppdatert og et som
blir stående fra i fjor.

Derfor tar hvert slikt felt begge former.
"""

from __future__ import annotations

from typing import Any


def resolve_number(app: Any, value: Any, default: float = 0.0) -> float:
    """Verdien, enten den *er* et tall eller er entiteten som holder tallet."""
    try:
        return float(value)
    except (TypeError, ValueError):
        pass
    if isinstance(value, str) and value:
        try:
            return float(app.get_state(value))
        except (TypeError, ValueError):
            return default
    return default
