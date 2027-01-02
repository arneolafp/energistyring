"""Tests for PriceEngine."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

from energistyring_price_engine import GridTariff, PriceEngine, PriceSlot

TZ = timezone(timedelta(hours=1))  # CET


def make_slot(hour: int, price: float, day_offset: int = 0) -> PriceSlot:
    """Helper to create a PriceSlot for a given hour."""
    base = datetime(2026, 3, 21, tzinfo=TZ) + timedelta(days=day_offset)
    return PriceSlot(
        price=price,
        start=base.replace(hour=hour, minute=0),
        end=base.replace(hour=hour + 1 if hour < 23 else 23, minute=0 if hour < 23 else 59),
    )


def make_raw_entry(hour: int, price: float, day: str = "2026-03-21") -> dict:
    start = datetime(2026, 3, 21, tzinfo=TZ) + timedelta(hours=hour)
    end = start + timedelta(hours=1)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "value": price,
    }


SAMPLE_PRICES = [
    1.687, 1.671, 1.668, 1.664, 1.657, 1.667, 1.668, 1.679,  # 00-07
    1.650, 1.609, 1.515, 1.437, 1.378, 1.385, 1.331, 1.383,  # 08-15
    1.543, 1.669, 1.750, 1.743, 1.737, 1.681, 1.625, 1.449,  # 16-23
]

SAMPLE_RAW = [make_raw_entry(h, p) for h, p in enumerate(SAMPLE_PRICES)]


@pytest.fixture
def mock_app():
    app = MagicMock()

    def get_state(entity, attribute=None):
        if attribute == "raw_today":
            return SAMPLE_RAW
        if attribute == "raw_tomorrow":
            return []
        if attribute == "tomorrow_valid":
            return False
        if attribute == "average":
            return sum(SAMPLE_PRICES) / len(SAMPLE_PRICES)
        if attribute is None:
            return str(SAMPLE_PRICES[10])  # current = hour 10 price
        return None

    app.get_state = get_state
    return app


class TestPriceSlot:
    def test_ordering_by_price(self):
        cheap = PriceSlot(1.0, datetime(2026, 3, 21, 10, tzinfo=TZ), datetime(2026, 3, 21, 11, tzinfo=TZ))
        expensive = PriceSlot(2.0, datetime(2026, 3, 21, 10, tzinfo=TZ), datetime(2026, 3, 21, 11, tzinfo=TZ))
        assert cheap < expensive

    def test_ordering_tiebreak_by_time(self):
        early = PriceSlot(1.0, datetime(2026, 3, 21, 8, tzinfo=TZ), datetime(2026, 3, 21, 9, tzinfo=TZ))
        late = PriceSlot(1.0, datetime(2026, 3, 21, 14, tzinfo=TZ), datetime(2026, 3, 21, 15, tzinfo=TZ))
        assert early < late

    def test_is_current(self):
        slot = PriceSlot(1.0, datetime(2026, 3, 21, 10, tzinfo=TZ), datetime(2026, 3, 21, 11, tzinfo=TZ))
        assert slot.is_current(datetime(2026, 3, 21, 10, 30, tzinfo=TZ))
        assert not slot.is_current(datetime(2026, 3, 21, 11, 0, tzinfo=TZ))
        assert not slot.is_current(datetime(2026, 3, 21, 9, 59, tzinfo=TZ))

    def test_duration_minutes(self):
        slot = PriceSlot(1.0, datetime(2026, 3, 21, 10, tzinfo=TZ), datetime(2026, 3, 21, 11, tzinfo=TZ))
        assert slot.duration_minutes == 60

        quarter = PriceSlot(1.0, datetime(2026, 3, 21, 10, tzinfo=TZ), datetime(2026, 3, 21, 10, 15, tzinfo=TZ))
        assert quarter.duration_minutes == 15


class TestPriceEngine:
    def test_get_today_slots(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        slots = engine.get_today_slots()
        assert len(slots) == 24
        assert slots[0].price == 1.687  # hour 0
        assert slots[14].price == 1.331  # hour 14 (cheapest)

    def test_proxy_tomorrow(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        today = engine.get_today_slots()
        proxy = engine.get_proxy_tomorrow(today)
        assert len(proxy) == len(today)
        # Proxy should be +24h
        assert proxy[0].start == today[0].start + timedelta(days=1)
        # Same prices
        assert proxy[0].price == today[0].price

    def test_get_available_slots_filtered(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        now = datetime(2026, 3, 21, 10, 0, tzinfo=TZ)
        deadline = datetime(2026, 3, 21, 16, 0, tzinfo=TZ)
        available = engine.get_available_slots(now, deadline)
        # Should include hours 10-15 (6 hours)
        assert len(available) == 6
        # Should be sorted by price (cheapest first)
        assert available[0].price <= available[1].price
        # Cheapest in this range should be hour 14 (1.331)
        assert available[0].price == 1.331

    def test_get_cheapest_slots(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        now = datetime(2026, 3, 21, 10, 0, tzinfo=TZ)
        deadline = datetime(2026, 3, 21, 16, 0, tzinfo=TZ)
        cheapest = engine.get_cheapest_slots(3, now, deadline)
        assert len(cheapest) == 3
        prices = [s.price for s in cheapest]
        assert prices == sorted(prices)

    def test_slot_rank(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        now = datetime(2026, 3, 21, 14, 30, tzinfo=TZ)  # Hour 14 = cheapest (1.331)
        rank, total = engine.slot_rank(now)
        assert total == 24
        assert rank == 0  # Cheapest slot

    def test_slot_rank_expensive(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        now = datetime(2026, 3, 21, 18, 30, tzinfo=TZ)  # Hour 18 = most expensive (1.750)
        rank, total = engine.slot_rank(now)
        assert total == 24
        assert rank == 23  # Most expensive

    def test_midnight_crossing(self, mock_app):
        engine = PriceEngine(mock_app, "sensor.nordpool")
        now = datetime(2026, 3, 21, 22, 0, tzinfo=TZ)
        deadline = datetime(2026, 3, 22, 7, 0, tzinfo=TZ)
        all_slots = engine.get_all_slots()
        available = engine.get_available_slots(now, deadline, all_slots)
        # Should include tonight (22,23) + tomorrow morning (0-6) via proxy
        assert len(available) >= 2  # At least tonight's slots
        # With proxy: tonight 22,23 + tomorrow 0-6 = 9 slots
        assert len(available) == 9


class TestKildeformer:
    """Parseren skal tåle formene kildene faktisk leverer."""

    def test_nordpool_gir_datetime_objekter(self, mock_app):
        """Nordpool-integrasjonen legger ekte datetime i attributtene.

        `fromisoformat()` kaster TypeError på dem. Før dette ble hele kurven
        forkastet i stillhet, og ingen last ville noen gang startet.
        """
        tz = timezone(timedelta(hours=1))
        raw = [
            {
                "start": datetime(2026, 12, 28, h, 0, tzinfo=tz),
                "end": datetime(2026, 12, 28, h + 1, 0, tzinfo=tz),
                "value": 1.0 + h,
            }
            for h in range(3)
        ]
        mock_app.get_state = MagicMock(return_value=raw)
        slots = PriceEngine(mock_app, "sensor.pris").get_today_slots()
        assert len(slots) == 3
        assert slots[0].price == 1.0
        assert slots[0].duration_minutes == 60

    def test_kilde_uten_slutt_laaner_av_neste(self, mock_app):
        """Strømpris-API-er oppgir bare start; neste post sier hvor det slutter."""
        raw = [
            {"start": "2026-12-28T00:00:00+01:00", "value": 1.5015},
            {"start": "2026-12-28T01:00:00+01:00", "value": 1.3235},
            {"start": "2026-12-28T02:00:00+01:00", "value": 1.3405},
        ]
        mock_app.get_state = MagicMock(return_value=raw)
        slots = PriceEngine(mock_app, "sensor.pris").get_today_slots()
        assert len(slots) == 3
        assert all(s.duration_minutes == 60 for s in slots), (
            "siste post skal låne lengden fra forrige, ikke anta en time"
        )
        assert slots[-1].price == 1.3405

    def test_kvarter_uten_slutt_blir_ikke_til_timer(self, mock_app):
        """Den lånte lengden må følge kilden, ikke en antatt time."""
        raw = [
            {"start": "2026-12-28T00:00:00+01:00", "value": 1.0},
            {"start": "2026-12-28T00:15:00+01:00", "value": 1.1},
            {"start": "2026-12-28T00:30:00+01:00", "value": 1.2},
        ]
        mock_app.get_state = MagicMock(return_value=raw)
        slots = PriceEngine(mock_app, "sensor.pris").get_today_slots()
        assert [s.duration_minutes for s in slots] == [15, 15, 15]

    def test_ukjent_form_varsler_i_stedet_for_aa_tie(self, mock_app, caplog):
        """En kurve som ikke kan leses må si fra — ellers starter ingen last."""
        mock_app.get_state = MagicMock(return_value=[{"tid": "00", "pris": 1.0}])
        slots = PriceEngine(mock_app, "sensor.pris").get_today_slots()
        assert slots == []
        assert "Ingen prisintervaller" in caplog.text


class TestNettleddet:
    """Energileddet er en del av det kunden betaler, og skal rangeres med.

    Satsene er hyttas egne slik de sto i desember 2026: 0,314 natt og helg,
    0,464 dag. 28. desember 2026 er en mandag.
    """

    TZ = timezone(timedelta(hours=1))

    def _slots(self, mock_app, poster, tariff):
        mock_app.get_state = MagicMock(
            side_effect=lambda e, **kw: poster if kw.get("attribute") else "unknown"
        )
        return PriceEngine(mock_app, "sensor.pris", tariff).get_today_slots()

    def _post(self, dag, time, verdi):
        start = datetime(2026, 12, dag, time, 0, tzinfo=self.TZ)
        return {"start": start, "end": start + timedelta(hours=1), "value": verdi}

    def test_dag_og_natt_faar_hver_sin_sats(self, mock_app):
        tariff = GridTariff(mock_app, day_rate=0.464, night_rate=0.314)
        slots = self._slots(
            mock_app,
            [self._post(28, 4, 1.0), self._post(28, 12, 1.0)],
            tariff,
        )
        natt, dag = sorted(slots, key=lambda s: s.start)
        assert round(natt.price, 4) == 1.314
        assert round(dag.price, 4) == 1.464

    def test_helga_gaar_paa_nattsats_hele_doegnet(self, mock_app):
        """Lørdag 26. desember 2026, midt på dagen."""
        tariff = GridTariff(mock_app, day_rate=0.464, night_rate=0.314)
        slots = self._slots(mock_app, [self._post(26, 12, 1.0)], tariff)
        assert round(slots[0].price, 4) == 1.314

    def test_nettleddet_kan_snu_rekkefolgen(self, mock_app):
        """Hele poenget. Uten leddet rangeres feil intervall først.

        Dagtimen har lavest spotpris, men høyest nettledd. Det kunden
        betaler er lavest i nattetimen, og det er den lasten skal gå i.
        """
        poster = [self._post(28, 4, 1.10), self._post(28, 12, 1.00)]

        uten = self._slots(mock_app, poster, None)
        assert sorted(uten)[0].start.hour == 12, "spot alene peker på dagtimen"

        tariff = GridTariff(mock_app, day_rate=0.464, night_rate=0.314)
        med = self._slots(mock_app, poster, tariff)
        assert sorted(med)[0].start.hour == 4, (
            "med nettleddet er nattetimen billigst - 1,414 mot 1,464"
        )

    def test_satsene_kan_ligge_i_hjelpere(self, mock_app):
        """Nettleia endrer seg ved nyttår; satsene skal kunne skrus da."""
        verdier = {
            "input_number.nettleie_dag": "0.72",
            "input_number.nettleie_natt": "0.49",
        }
        poster = [self._post(28, 12, 1.0)]

        def svar(e, **kw):
            if kw.get("attribute"):
                return poster
            return verdier.get(e, "unknown")

        mock_app.get_state = MagicMock(side_effect=svar)
        tariff = GridTariff(
            mock_app,
            day_rate="input_number.nettleie_dag",
            night_rate="input_number.nettleie_natt",
        )
        slots = PriceEngine(mock_app, "sensor.pris", tariff).get_today_slots()
        assert round(slots[0].price, 4) == 1.72

    def test_stedfortrederen_bytter_sats_naar_fredag_blir_loerdag(self, mock_app):
        """Morgendagens priser mangler før kl. 13, og da brukes dagens kurve.

        Blir den forskjøvet uten at satsen følger med, planlegges helga mot
        hverdagstall. 25. desember 2026 er en fredag.
        """
        tariff = GridTariff(mock_app, day_rate=0.464, night_rate=0.314)
        poster = [self._post(25, 12, 1.0)]
        mock_app.get_state = MagicMock(
            side_effect=lambda e, **kw: poster if kw.get("attribute") else "unknown"
        )
        motor = PriceEngine(mock_app, "sensor.pris", tariff)
        fredag = motor.get_today_slots()
        assert round(fredag[0].price, 4) == 1.464

        loerdag = motor.get_proxy_tomorrow(fredag)
        assert loerdag[0].start.weekday() == 5
        assert round(loerdag[0].price, 4) == 1.314, (
            "satsen maa foelge med naar intervallet skyves inn i helga"
        )


class TestFastpris:
    """Med fastpris er spotkurven ikke en pris kunden betaler.

    2.1.2027: laderen sto av halve natta for å spare noen øre på en
    spotpris som Norgespris uansett dekker, mens effekten sto ledig.
    """

    TZ = timezone(timedelta(hours=1))

    def _engine(self, forbruk, cap=1000, tariff=True):
        from energistyring_price_engine import FixedPrice

        app = MagicMock()
        start = datetime(2026, 12, 28, 4, 0, tzinfo=self.TZ)
        poster = [
            {"start": start, "end": start + timedelta(hours=1), "value": 2.0},
            {"start": start + timedelta(hours=8),
             "end": start + timedelta(hours=9), "value": 3.0},
        ]

        def get_state(entity, attribute=None, **kw):
            if attribute:
                return poster
            if entity == "sensor.maaned":
                return forbruk
            return "2.5"

        app.get_state = MagicMock(side_effect=get_state)
        grid = GridTariff(app, day_rate=0.515, night_rate=0.347) if tariff else None
        fixed = FixedPrice(app, 0.5, cap, "sensor.maaned")
        return PriceEngine(app, "sensor.pris", grid, fixed)

    def test_under_taket_koster_alle_intervaller_fastprisen(self):
        engine = self._engine("400")
        assert engine.fixed_active
        natt, dag = sorted(engine.get_today_slots(), key=lambda s: s.start)
        assert round(natt.price, 3) == 0.847
        assert round(dag.price, 3) == 1.015

    def test_uten_nettledd_er_alt_likt_og_det_tidligste_foerst(self):
        slots = sorted(self._engine("400", tariff=False).get_today_slots())
        assert [s.price for s in slots] == [0.5, 0.5]
        assert slots[0].start.hour == 4

    def test_over_taket_gjelder_spotprisen(self):
        engine = self._engine("1000.5")
        assert not engine.fixed_active
        natt, dag = sorted(engine.get_today_slots(), key=lambda s: s.start)
        assert round(natt.price, 3) == 2.347
        assert round(dag.price, 3) == 3.515

    def test_teller_som_ikke_svarer_er_ikke_et_fullt_tak(self):
        assert self._engine("unavailable").fixed_active

    def test_uten_tak_gjelder_fastprisen_alltid(self):
        assert self._engine("99999", cap=0).fixed_active

    def test_prisen_naa_foelger_fastprisen(self):
        engine = self._engine("400")
        moment = datetime(2026, 12, 28, 12, 0, tzinfo=self.TZ)
        assert round(engine.total_price_at(moment), 3) == 1.015

    def test_pris_null_er_spotpris(self):
        from energistyring_price_engine import FixedPrice

        assert not FixedPrice(MagicMock(), 0.0).active
