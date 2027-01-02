"""Tests for ManagedLoad."""

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, call

import pytest

from energistyring_load_resolver import LoadResolver
from energistyring_load_schedule import LAYER, ScheduledLoad, plan_loads
from energistyring_load_writer import LoadWriter
from energistyring_price_engine import PriceEngine, PriceSlot

TZ = timezone(timedelta(hours=1))

SAMPLE_PRICES = [
    1.687, 1.671, 1.668, 1.664, 1.657, 1.667, 1.668, 1.679,
    1.650, 1.609, 1.515, 1.437, 1.378, 1.385, 1.331, 1.383,
    1.543, 1.669, 1.750, 1.743, 1.737, 1.681, 1.625, 1.449,
]


def make_slots(prices: list[float], base_date: str = "2026-03-21") -> list[PriceSlot]:
    """Create hourly PriceSlots from a price list."""
    slots = []
    base = datetime.fromisoformat(f"{base_date}T00:00:00+01:00")
    for h, p in enumerate(prices):
        start = base + timedelta(hours=h)
        end = base + timedelta(hours=h + 1)
        slots.append(PriceSlot(price=p, start=start, end=end))
    return slots


@pytest.fixture
def mock_app():
    app = MagicMock()
    state_map = {
        "input_number.vvb_timer_behov": "4",
        "input_number.vvb_deadline": "6",
        "input_number.vvb_makspris": "0",
        "input_boolean.spotpris_vvb_aktiv": "on",
        "switch.vvb": "off",
    }
    app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))
    return app


@pytest.fixture
def mock_price_engine():
    engine = MagicMock(spec=PriceEngine)
    engine.current_price = 1.5
    return engine


@pytest.fixture
def vvb_config():
    return {
        "name": "VVB",
        "switch": "switch.vvb",
        "hours_needed_entity": "input_number.vvb_timer_behov",
        "deadline_entity": "input_number.vvb_deadline",
        "max_price_entity": "input_number.vvb_makspris",
        "enabled_entity": "input_boolean.spotpris_vvb_aktiv",
    }


class TestManagedLoad:
    def test_basic_properties(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        assert load.name == "VVB"
        assert load.hours_needed == 4.0
        assert load.deadline_hour == 6
        assert load.is_enabled()

    def test_deadline_wraps_to_tomorrow(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        now = datetime(2026, 3, 21, 10, 0, tzinfo=TZ)  # 10:00, deadline=6
        deadline = load.get_deadline(now)
        assert deadline.day == 22  # Tomorrow
        assert deadline.hour == 6

    def test_deadline_today_if_not_passed(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        now = datetime(2026, 3, 21, 3, 0, tzinfo=TZ)  # 03:00, deadline=6
        deadline = load.get_deadline(now)
        assert deadline.day == 21  # Today
        assert deadline.hour == 6

    def test_schedule_picks_cheapest(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        all_slots = make_slots(SAMPLE_PRICES)
        # Proxy tomorrow
        tomorrow = [
            PriceSlot(s.price, s.start + timedelta(days=1), s.end + timedelta(days=1))
            for s in all_slots
        ]
        combined = all_slots + tomorrow

        now = datetime(2026, 3, 21, 22, 0, tzinfo=TZ)
        mock_price_engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in combined if slot.end > n and slot.start < d]
            )
        )

        load.update_schedule(now, combined)
        assert len(load.schedule) == 4  # 4 hours needed
        # All scheduled slots should be cheaper than unscheduled ones
        scheduled_prices = {s.price for s in load.schedule}
        assert max(scheduled_prices) <= min(
            s.price for s in combined
            if s.end > now and s.start < load.get_deadline(now) and s not in load.schedule
        )

    def test_should_be_on_respects_schedule(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)

        # Manually set schedule
        load.schedule = [
            PriceSlot(1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
            PriceSlot(1.4, datetime(2026, 3, 22, 3, tzinfo=TZ), datetime(2026, 3, 22, 4, tzinfo=TZ)),
        ]

        assert load.should_be_on(now)
        assert not load.should_be_on(datetime(2026, 3, 22, 4, 30, tzinfo=TZ))

    def test_max_price_blocks(self, mock_app, mock_price_engine, vvb_config):
        state_map = {
            "input_number.vvb_timer_behov": "4",
            "input_number.vvb_deadline": "6",
            "input_number.vvb_makspris": "1.35",  # Cap at 1.35
            "input_boolean.spotpris_vvb_aktiv": "on",
            "switch.vvb": "off",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))

        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)

        # Intervallets egen pris er over taket.
        load.schedule = [
            PriceSlot(1.40, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)
        assert not load.should_be_on(now)  # Blocked by price cap

    def test_taket_maaler_mot_totalprisen_ikke_mot_spot(
        self, mock_app, mock_price_engine, vvb_config
    ):
        """Taket er kroner på regninga, ikke kroner på børsen.

        Intervallet koster 1,40 med nettleddet på (1,086 i spot pluss
        nattsatsen 0,314). Spotprisen alene ligger under taket, så den gamle
        sammenligningen slapp timen igjennom — og lasten gikk i en time som
        var dyrere enn taket brukeren satte.
        """
        state_map = {
            "input_number.vvb_timer_behov": "4",
            "input_number.vvb_deadline": "6",
            "input_number.vvb_makspris": "1.35",
            "input_boolean.spotpris_vvb_aktiv": "on",
            "switch.vvb": "off",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))

        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        mock_price_engine.current_price = 1.086  # under taket, isolert sett

        load.schedule = [
            PriceSlot(1.40, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)
        assert not load.should_be_on(now)

    def test_submit_ber_om_paa_i_et_planlagt_intervall(
        self, mock_app, mock_price_engine, vvb_config
    ):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        resolver = LoadResolver()
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)
        load.schedule = [
            PriceSlot(1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        load.submit(now, resolver)
        assert resolver.resolve("switch.vvb").desired is True
        assert resolver.layers_on("switch.vvb") == (LAYER,)

    def test_submit_ber_om_av_utenfor_planen(
        self, mock_app, mock_price_engine, vvb_config
    ):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        resolver = LoadResolver()
        load.schedule = [
            PriceSlot(1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        load.submit(datetime(2026, 3, 22, 9, 0, tzinfo=TZ), resolver)
        assert resolver.resolve("switch.vvb").desired is False

    def test_planleggeren_skriver_aldri_selv(
        self, mock_app, mock_price_engine, vvb_config
    ):
        """Hele porteringens poeng: ett ønske inn, null skrivinger ut."""
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)
        load.schedule = [
            PriceSlot(1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        load.submit(now, LoadResolver())
        mock_app.turn_on.assert_not_called()
        mock_app.turn_off.assert_not_called()

    def test_en_avslaatt_last_slippes_helt(
        self, mock_app, mock_price_engine, vvb_config
    ):
        """Slås den styrte lasten av, skal eieren få bryteren tilbake —
        ikke arve et stående ønske om «av»."""
        resolver = LoadResolver()
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)
        slot = PriceSlot(
            1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)
        )

        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        load.schedule = [slot]
        load.submit(now, resolver)
        assert not resolver.resolve("switch.vvb").untouched

        state_map = {
            "input_number.vvb_timer_behov": "4",
            "input_number.vvb_deadline": "6",
            "input_number.vvb_makspris": "0",
            "input_boolean.spotpris_vvb_aktiv": "off",
            "switch.vvb": "on",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))
        load.submit(now, resolver)
        assert resolver.resolve("switch.vvb").untouched


class TestSammenMedEnergistyringa:
    """Planleggeren vil ha lasten på; vakten krever den av.

    Dette er konflikten porteringen fantes for å løse. Før gikk begge rett
    på bryteren og slo hverandre ut, tick etter tick.
    """

    @pytest.fixture
    def oppsett(self, mock_app, mock_price_engine, vvb_config):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        load.schedule = [
            PriceSlot(1.3, datetime(2026, 3, 22, 2, tzinfo=TZ), datetime(2026, 3, 22, 3, tzinfo=TZ)),
        ]
        return load, LoadResolver(), LoadWriter(mock_app), mock_app

    def test_vakten_nekter_og_planleggeren_taper(self, oppsett):
        load, resolver, writer, app = oppsett
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)

        load.submit(now, resolver)
        resolver.request("effektvakt", "switch.vvb", False, binding=True)
        writer.apply({"switch.vvb": resolver.resolve("switch.vvb")})

        app.turn_on.assert_not_called()

    def test_planleggeren_faar_den_paa_naar_nektet_slippes(self, oppsett):
        load, resolver, writer, app = oppsett
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)

        load.submit(now, resolver)
        resolver.request("effektvakt", "switch.vvb", False, binding=True)
        writer.apply({"switch.vvb": resolver.resolve("switch.vvb")})

        resolver.release("effektvakt", "switch.vvb")
        writer.apply({"switch.vvb": resolver.resolve("switch.vvb")})
        app.turn_on.assert_called_once_with("switch.vvb")

    def test_forklaringen_navngir_begge(self, oppsett):
        load, resolver, _, _ = oppsett
        now = datetime(2026, 3, 22, 2, 30, tzinfo=TZ)

        load.submit(now, resolver)
        resolver.request(
            "effektvakt", "switch.vvb", False, binding=True, reason="prognose over grense"
        )
        tekst = resolver.resolve("switch.vvb").explanation
        assert "nektet av effektvakt" in tekst
        assert "planlagt intervall" in tekst


class TestAutoCalc:
    def test_percent_based(self, mock_app, mock_price_engine):
        state_map = {
            "input_number.lader_maal_soc": "80",
            "input_number.lader_navaerende_soc": "30",
            "input_number.lader_timer_behov": "0",
            "input_number.lader_deadline": "7",
            "input_boolean.spotpris_lader_aktiv": "on",
            "switch.ladet": "off",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))

        config = {
            "name": "Lader",
            "switch": "switch.ladet",
            "hours_needed_entity": "input_number.lader_timer_behov",
            "deadline_entity": "input_number.lader_deadline",
            "enabled_entity": "input_boolean.spotpris_lader_aktiv",
            "auto_calc": {
                "target_entity": "input_number.lader_maal_soc",
                "current_entity": "input_number.lader_navaerende_soc",
                "power_kw": 3.6,
                "capacity": 64,
                "unit_type": "percent",
            },
        }

        load = ScheduledLoad(mock_app, mock_price_engine, config)
        # (80-30)/100 * 64 = 32 kWh, 32/3.6 = 8.89h → ceil to 9.0 (quarter)
        assert load.hours_needed == 9.0

    def test_absolute_based(self, mock_app, mock_price_engine):
        state_map = {
            "input_number.vvb_sp": "65",
            "sensor.vvb_temperatur": "40",
            "input_number.vvb_timer_behov": "0",
            "input_number.vvb_deadline": "6",
            "input_boolean.spotpris_vvb_aktiv": "on",
            "switch.vvb": "off",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))

        config = {
            "name": "VVB",
            "switch": "switch.vvb",
            "hours_needed_entity": "input_number.vvb_timer_behov",
            "deadline_entity": "input_number.vvb_deadline",
            "enabled_entity": "input_boolean.spotpris_vvb_aktiv",
            "auto_calc": {
                "target_entity": "input_number.vvb_sp",
                "current_entity": "sensor.vvb_temperatur",
                "power_kw": 2.0,
                "kwh_per_unit": 0.15,
                "unit_type": "absolute",
            },
        }

        load = ScheduledLoad(mock_app, mock_price_engine, config)
        # (65-40) * 0.15 = 3.75 kWh, 3.75/2.0 = 1.875h → ceil to 2.0
        assert load.hours_needed == 2.0

    def test_target_reached(self, mock_app, mock_price_engine):
        state_map = {
            "input_number.lader_maal_soc": "80",
            "input_number.lader_navaerende_soc": "85",  # Already above target
            "input_number.lader_timer_behov": "0",
            "input_number.lader_deadline": "7",
            "switch.ladet": "off",
        }
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: state_map.get(e, "unknown"))

        config = {
            "name": "Lader",
            "switch": "switch.ladet",
            "hours_needed_entity": "input_number.lader_timer_behov",
            "deadline_entity": "input_number.lader_deadline",
            "auto_calc": {
                "target_entity": "input_number.lader_maal_soc",
                "current_entity": "input_number.lader_navaerende_soc",
                "power_kw": 3.6,
                "capacity": 64,
                "unit_type": "percent",
            },
        }

        load = ScheduledLoad(mock_app, mock_price_engine, config)
        assert load.hours_needed == 0.0


class TestVinduer:
    """Planen slått sammen til sammenhengende vinduer.

    Med kvartersoppløsning blir fire timer seksten intervaller. Vises de som
    seksten rader, er planen ulesbar — og da hjelper det ikke at den er
    riktig.
    """

    def _load(self, mock_app, mock_price_engine, vvb_config, slots):
        load = ScheduledLoad(mock_app, mock_price_engine, vvb_config)
        load.schedule = slots
        return load

    def test_tom_plan_gir_ingen_vinduer(self, mock_app, mock_price_engine, vvb_config):
        load = self._load(mock_app, mock_price_engine, vvb_config, [])
        assert load.windows() == []

    def test_timer_paa_rad_blir_ett_vindu(self, mock_app, mock_price_engine, vvb_config):
        timer = make_slots(SAMPLE_PRICES)[2:6]  # 02-06
        load = self._load(mock_app, mock_price_engine, vvb_config, timer)

        vinduer = load.windows()
        assert len(vinduer) == 1
        assert vinduer[0]["label"] == "02:00–06:00"
        assert vinduer[0]["hours"] == 4.0

    def test_et_hull_deler_planen(self, mock_app, mock_price_engine, vvb_config):
        alle = make_slots(SAMPLE_PRICES)
        load = self._load(mock_app, mock_price_engine, vvb_config, alle[2:4] + alle[8:9])

        vinduer = load.windows()
        assert [v["label"] for v in vinduer] == ["02:00–04:00", "08:00–09:00"]

    def test_rekkefoelgen_spiller_ingen_rolle(self, mock_app, mock_price_engine, vvb_config):
        """Planen er sortert på pris, ikke på tid. Vinduene må sortere selv."""
        alle = make_slots(SAMPLE_PRICES)
        rotete = [alle[5], alle[2], alle[4], alle[3]]
        load = self._load(mock_app, mock_price_engine, vvb_config, rotete)

        vinduer = load.windows()
        assert len(vinduer) == 1
        assert vinduer[0]["label"] == "02:00–06:00"

    def test_prisspennet_foelger_vinduet(self, mock_app, mock_price_engine, vvb_config):
        timer = make_slots(SAMPLE_PRICES)[2:6]
        load = self._load(mock_app, mock_price_engine, vvb_config, timer)

        vindu = load.windows()[0]
        assert vindu["min_price"] == min(SAMPLE_PRICES[2:6])
        assert vindu["max_price"] == max(SAMPLE_PRICES[2:6])

    def test_kvarter_slaas_sammen_som_timer(self, mock_app, mock_price_engine, vvb_config):
        base = datetime.fromisoformat("2026-03-21T02:00:00+01:00")
        kvarter = [
            PriceSlot(
                price=1.0,
                start=base + timedelta(minutes=15 * i),
                end=base + timedelta(minutes=15 * (i + 1)),
            )
            for i in range(8)
        ]
        load = self._load(mock_app, mock_price_engine, vvb_config, kvarter)

        vinduer = load.windows()
        assert len(vinduer) == 1, "åtte kvarter på rad er ett vindu, ikke åtte"
        assert vinduer[0]["label"] == "02:00–04:00"
        assert vinduer[0]["hours"] == 2.0

    def test_planen_er_med_i_statusen(self, mock_app, mock_price_engine, vvb_config):
        timer = make_slots(SAMPLE_PRICES)[2:6]
        load = self._load(mock_app, mock_price_engine, vvb_config, timer)

        status = load.get_status()
        assert status["scheduled_slots"] == 4
        assert [v["label"] for v in status["windows"]] == ["02:00–06:00"]


class TestBehovsmodellen:
    """Etterslep og reserve, som svarer på hver sin ting.

    Tallene er hyttas egne: 200 l bereder på 1,95 kW, 0,23 kWh per grad,
    2,0 kWh per person og døgn.
    """

    BASE = {
        "name": "VVB",
        "switch": "switch.vvb",
        "hours_needed_entity": "input_number.vvb_timer_behov",
        "deadline_entity": "input_number.vvb_deadline",
    }

    def _load(self, mock_app, mock_price_engine, auto_calc, states):
        full = dict(states)
        full.setdefault("input_number.vvb_deadline", "6")
        mock_app.get_state = MagicMock(side_effect=lambda e, **kw: full.get(e, "unknown"))
        return ScheduledLoad(
            mock_app, mock_price_engine, {**self.BASE, "auto_calc": auto_calc}
        )

    def test_personer_alene_uten_sensor(self, mock_app, mock_price_engine):
        """Den vanlige veien inn: belegget vet man, tanken er ikke målt."""
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
            },
            {"input_number.hytta_antall_personer": "4"},
        )
        # 4 x 2,0 = 8 kWh; 8 / 1,95 = 4,10 t → opp til 4,25
        assert load.hours_needed == 4.25

    def test_vedlikehold_holder_tanken_naar_hytta_er_tom(
        self, mock_app, mock_price_engine
    ):
        """Gulvet, som står i stedet for etterslepet til MV er montert.

        Uten det går tanken kald mens hytta står tom, og hele oppvarmingen
        kommer som én topp ved ankomst — oppå romvarmen.
        """
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
                "min_hours": 1.5,
            },
            {"input_number.hytta_antall_personer": "0"},
        )
        assert load.hours_needed == 1.5

    def test_vedlikehold_stabler_seg_ikke_oppa_reserven(
        self, mock_app, mock_price_engine
    ):
        """Et gulv, ikke et tillegg. Er det folk der, dekker reserven alt."""
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
                "min_hours": 1.5,
            },
            {"input_number.hytta_antall_personer": "4"},
        )
        assert load.hours_needed == 4.25

    def test_vedlikehold_loefter_et_for_lite_behov(
        self, mock_app, mock_price_engine
    ):
        """Én person ber om 1,25 t. Gulvet på 2 t vinner."""
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
                "min_hours": 2.0,
            },
            {"input_number.hytta_antall_personer": "1"},
        )
        assert load.hours_needed == 2.0

    def test_vedlikehold_pensjoneres_med_null(self, mock_app, mock_price_engine):
        """Når MV er montert settes gulvet til 0, og det er borte."""
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
                "min_hours": 0,
            },
            {"input_number.hytta_antall_personer": "0"},
        )
        assert load.hours_needed == 0

    def test_vedlikehold_kan_komme_fra_en_hjelper(
        self, mock_app, mock_price_engine
    ):
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
                "min_hours": "input_number.vvb_vedlikehold_timer",
            },
            {
                "input_number.hytta_antall_personer": "0",
                "input_number.vvb_vedlikehold_timer": "1.25",
            },
        )
        assert load.hours_needed == 1.25

    def test_tom_hytte_trenger_ingenting(self, mock_app, mock_price_engine):
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
            },
            {"input_number.hytta_antall_personer": "0"},
        )
        assert load.hours_needed == 0.0

    def test_etterslep_og_reserve_legges_sammen(self, mock_app, mock_price_engine):
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "target_entity": "input_number.vvb_sp",
                "current_entity": "sensor.vvb_temperatur",
                "kwh_per_unit": 0.23,
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
            },
            {
                "input_number.vvb_sp": "65",
                "sensor.vvb_temperatur": "50",
                "input_number.hytta_antall_personer": "2",
            },
        )
        # etterslep 15 x 0,23 = 3,45; reserve 2 x 2,0 = 4,0; sum 7,45
        # 7,45 / 1,95 = 3,82 t → opp til 4,0
        assert load.hours_needed == 4.0

    def test_maalet_naadd_men_folk_er_der(self, mock_app, mock_price_engine):
        """Forskjellen fra den gamle modellen.

        Tanken er varm nok nå, men fire personer skal dusje. Et rent
        etterslepsregnestykke ville svart null og latt dem gå tomme.
        """
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "target_entity": "input_number.vvb_sp",
                "current_entity": "sensor.vvb_temperatur",
                "kwh_per_unit": 0.23,
                "power_kw": 1.95,
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": 2.0,
            },
            {
                "input_number.vvb_sp": "65",
                "sensor.vvb_temperatur": "67",
                "input_number.hytta_antall_personer": "4",
            },
        )
        assert load.hours_needed == 4.25

    def test_kalibreringen_kan_ligge_i_hjelpere(self, mock_app, mock_price_engine):
        """Tallene skal kunne justeres uten å gå via konfigurasjonsflyten."""
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "power_kw": "input_number.vvb_effekt_kw",
                "persons_entity": "input_number.hytta_antall_personer",
                "kwh_per_person": "input_number.vvb_kwh_per_person",
            },
            {
                "input_number.vvb_effekt_kw": "1.95",
                "input_number.hytta_antall_personer": "4",
                "input_number.vvb_kwh_per_person": "2.0",
            },
        )
        assert load.hours_needed == 4.25

    def test_ulest_sensor_faller_ikke_tilbake_paa_null_grader(
        self, mock_app, mock_price_engine
    ):
        """En sensor som ikke svarer skal ikke se ut som en iskald tank.

        `_get_float` gir 0 på «unknown». Uten vern ville etterslepet blitt
        65 grader, og berederen hadde fått beskjed om å gå i sju timer.
        """
        load = self._load(
            mock_app,
            mock_price_engine,
            {
                "target_entity": "input_number.vvb_sp",
                "current_entity": "sensor.vvb_temperatur",
                "kwh_per_unit": 0.23,
                "power_kw": 1.95,
            },
            {"input_number.vvb_sp": "65"},
        )
        assert load.hours_needed < 7.0, (
            "en død sensor må ikke leses som 0 grader i tanken"
        )


class TestFristMedDato:
    """En frist flere døgn fram: timene fordeles, de tas ikke på forskudd."""

    NOW = datetime(2026, 3, 21, 0, 0, tzinfo=TZ)

    def _load(self, deadline: str, hours: str = "28"):
        app = MagicMock()
        states = {
            "input_number.lader_timer": hours,
            "input_datetime.lader_frist": deadline,
        }
        app.get_state = MagicMock(side_effect=lambda e, **kw: states.get(e, "unknown"))
        engine = MagicMock(spec=PriceEngine)
        today = make_slots(SAMPLE_PRICES)
        known = today + [
            PriceSlot(s.price, s.start + timedelta(days=1), s.end + timedelta(days=1))
            for s in today
        ]
        engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in known if slot.end > n and slot.start < d]
            )
        )
        load = ScheduledLoad(
            app,
            engine,
            {
                "name": "Lader",
                "switch": "switch.ladet",
                "hours_needed_entity": "input_number.lader_timer",
                "deadline_entity": "input_datetime.lader_frist",
            },
        )
        return load, known

    def test_datoen_leses_som_lokal_tid(self):
        load, _ = self._load("2026-03-25 00:00:00")

        assert load.get_deadline(self.NOW) == datetime(2026, 3, 25, 0, 0, tzinfo=TZ)

    def test_fire_doegn_gir_en_jevn_andel(self):
        """28 timer over 96, med 48 kjente: halvparten nå, resten venter."""
        load, _ = self._load("2026-03-25 00:00:00")

        load.update_schedule(self.NOW)

        assert len(load.schedule) == 14
        assert load.get_status()["planned_hours"] == 14.0

    def test_andelen_legges_i_de_billigste_kjente_timene(self):
        load, known = self._load("2026-03-25 00:00:00")

        load.update_schedule(self.NOW)

        chosen = {s.start for s in load.schedule}
        dearest_chosen = max(s.price for s in load.schedule)
        cheapest_left = min(s.price for s in known if s.start not in chosen)
        assert dearest_chosen <= cheapest_left

    def test_det_som_utsettes_faar_alltid_plass(self):
        """60 timer igjen, 50 trengs, 48 er kjente. Andelen er 40, og de 10
        som venter får plass i de 12 timene etter de kjente."""
        load, _ = self._load("2026-03-23 12:00:00", hours="50")

        load.update_schedule(self.NOW)

        assert len(load.schedule) == 40
        assert 50 - 40 <= 60 - 48

    def test_et_umulig_behov_tar_alle_kjente_timer(self):
        """70 timer på 60 går ikke. Da tas alt som finnes."""
        load, known = self._load("2026-03-23 12:00:00", hours="70")

        load.update_schedule(self.NOW)

        assert len(load.schedule) == len(known)

    def test_kvoten_er_aldri_stoerre_enn_behovet(self):
        assert ScheduledLoad.quota(
            4, self.NOW, self.NOW + timedelta(hours=48), self.NOW + timedelta(hours=49)
        ) <= 4

    def test_frist_innenfor_kjente_priser_tar_alt(self):
        load, _ = self._load("2026-03-22 06:00:00", hours="4")

        load.update_schedule(self.NOW)

        assert len(load.schedule) == 4
        assert all(s.end <= datetime(2026, 3, 22, 6, 0, tzinfo=TZ) for s in load.schedule)

    def test_en_passert_frist_toemmer_planen(self):
        load, _ = self._load("2026-03-20 08:00:00")

        load.update_schedule(self.NOW)

        assert load.schedule == []
        assert not load.should_be_on(self.NOW)
        assert "passert" in load._reason(self.NOW, False)

    def test_en_uleselig_frist_toemmer_planen(self):
        load, _ = self._load("unknown")

        load.update_schedule(self.NOW)

        assert load.schedule == []
        assert "kan ikke leses" in load._reason(self.NOW, False)

    def test_bare_klokkeslett_betyr_neste_gang(self):
        load, _ = self._load("07:00:00")

        assert load.get_deadline(self.NOW) == datetime(2026, 3, 21, 7, 0, tzinfo=TZ)
        late = datetime(2026, 3, 21, 9, 0, tzinfo=TZ)
        assert load.get_deadline(late) == datetime(2026, 3, 22, 7, 0, tzinfo=TZ)

    def test_andelen_retter_seg_naar_behovet_synker(self):
        """Dagen etter er halve behovet dekket. Andelen følger det som
        gjenstår, ikke det som var planen."""
        load, _ = self._load("2026-03-25 00:00:00", hours="14")
        later = self.NOW + timedelta(hours=24)

        load.update_schedule(later)

        # 14 timer over 72, med 24 kjente: 14 * 24/72 = 4,67 → 5 intervaller
        assert len(load.schedule) == 5


class TestEffektbudsjett:
    """Lastene deler på effekten i stedet for å velge de samme timene."""

    NOW = datetime(2026, 3, 21, 0, 0, tzinfo=TZ)

    def _loads(self, vvb_hours="2", lader_hours="4", lader_frist="2026-03-22 00:00:00"):
        app = MagicMock()
        states = {
            "input_number.vvb_timer": vvb_hours,
            "input_number.vvb_deadline": "6",
            "input_number.lader_timer": lader_hours,
            "input_datetime.lader_frist": lader_frist,
        }
        app.get_state = MagicMock(side_effect=lambda e, **kw: states.get(e, "unknown"))
        engine = MagicMock(spec=PriceEngine)
        known = make_slots(SAMPLE_PRICES)
        engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in known if slot.end > n and slot.start < d]
            )
        )
        vvb = ScheduledLoad(app, engine, {
            "name": "VVB", "switch": "switch.vvb", "power_kw": 2.0,
            "hours_needed_entity": "input_number.vvb_timer",
            "deadline_entity": "input_number.vvb_deadline",
        })
        lader = ScheduledLoad(app, engine, {
            "name": "Lader", "switch": "switch.ladet", "power_kw": 1.4,
            "hours_needed_entity": "input_number.lader_timer",
            "deadline_entity": "input_datetime.lader_frist",
        })
        return vvb, lader

    @staticmethod
    def _starts(load):
        return {s.start for s in load.schedule}

    def test_uten_budsjett_velger_begge_de_samme_timene(self):
        """Slik det var: med samme frist tar begge nattens billigste timer,
        og havner oppå hverandre."""
        vvb, lader = self._loads(lader_frist="2026-03-21 06:00:00", lader_hours="3")

        occupied = plan_loads([vvb, lader], self.NOW)

        assert self._starts(vvb) <= self._starts(lader)
        assert max(occupied.values()) == pytest.approx(3.4)
        assert vvb.over_budget_slots == 0 and lader.over_budget_slots == 0

    def test_med_trangt_budsjett_faar_de_hver_sine_timer(self):
        """3 kW rommer én av dem, ikke begge (2,0 + 1,4)."""
        vvb, lader = self._loads(lader_frist="2026-03-21 06:00:00", lader_hours="3")

        occupied = plan_loads([vvb, lader], self.NOW, budget_kw=3.0)

        assert not (self._starts(vvb) & self._starts(lader))
        assert max(occupied.values()) <= 3.0
        assert len(vvb.schedule) == 2 and len(lader.schedule) == 3

    def test_med_romslig_budsjett_endres_ingenting(self):
        vvb, lader = self._loads(lader_frist="2026-03-21 06:00:00", lader_hours="3")
        alene_vvb, alene_lader = self._loads(lader_frist="2026-03-21 06:00:00", lader_hours="3")
        alene_vvb.update_schedule(self.NOW)
        alene_lader.update_schedule(self.NOW)

        plan_loads([vvb, lader], self.NOW, budget_kw=9.5)

        assert self._starts(vvb) == self._starts(alene_vvb)
        assert self._starts(lader) == self._starts(alene_lader)

    def test_den_med_minst_tid_til_overs_velger_foerst(self):
        """Berederen må være ferdig kl. 06 og har fire timer å gå på.
        Laderen har hele døgnet. Berederen får de billigste timene før
        06, uansett hvilken rekkefølge de står i."""
        vvb, lader = self._loads()
        alene, _ = self._loads()
        alene.update_schedule(self.NOW)

        plan_loads([lader, vvb], self.NOW, budget_kw=3.0)

        assert self._starts(vvb) == self._starts(alene)
        assert not (self._starts(vvb) & self._starts(lader))

    def test_den_fleksible_flytter_seg_til_de_billigste_ledige(self):
        vvb, lader = self._loads()

        plan_loads([vvb, lader], self.NOW, budget_kw=3.0)

        taken = self._starts(vvb)
        free = [s for s in make_slots(SAMPLE_PRICES) if s.start not in taken]
        cheapest_free = sorted(s.price for s in free)[:4]
        assert sorted(s.price for s in lader.schedule) == cheapest_free

    def test_fristen_gaar_foran_budsjettet(self):
        """Seks timer før kl. 06, og begge trenger fem. Det går ikke uten
        overlapp. Begge får timene sine, og overlappet telles."""
        vvb, lader = self._loads(
            vvb_hours="5", lader_hours="5", lader_frist="2026-03-21 06:00:00"
        )

        plan_loads([vvb, lader], self.NOW, budget_kw=3.0)

        assert len(vvb.schedule) == 5 and len(lader.schedule) == 5
        assert vvb.over_budget_slots + lader.over_budget_slots == 4

    def test_en_last_uten_effekt_teller_ikke_i_budsjettet(self):
        vvb, lader = self._loads(lader_frist="2026-03-21 06:00:00", lader_hours="3")
        lader.power_kw = 0.0
        alene, _ = self._loads()
        alene.update_schedule(self.NOW)

        plan_loads([vvb, lader], self.NOW, budget_kw=2.0)

        assert self._starts(vvb) == self._starts(alene)
        assert lader.over_budget_slots == 0

    def test_en_last_uten_behov_tar_ingen_plass(self):
        vvb, lader = self._loads(vvb_hours="0")

        occupied = plan_loads([vvb, lader], self.NOW, budget_kw=3.0)

        assert vvb.schedule == []
        assert max(occupied.values()) == 1.4

    def test_statusen_viser_effekt_og_overskridelser(self):
        vvb, lader = self._loads()

        plan_loads([vvb, lader], self.NOW, budget_kw=3.0)

        status = vvb.get_status()
        assert status["power_kw"] == 2.0
        assert status["over_budget_slots"] == 0


class TestReserveIBudsjettet:
    """Grunnforbruket går av budsjettet, time for time."""

    NOW = TestEffektbudsjett.NOW

    @staticmethod
    def _loads():
        # Samme frist, så begge vil ha nattens billigste timer.
        return TestEffektbudsjett()._loads(
            lader_frist="2026-03-21 06:00:00", lader_hours="3"
        )

    @staticmethod
    def _starts(load):
        return {s.start for s in load.schedule}

    def test_uten_reserve_faar_de_plass_sammen(self):
        vvb, lader = self._loads()
        plan_loads([vvb, lader], self.NOW, None, 5.0)
        assert self._starts(vvb) & self._starts(lader)

    def test_reserve_skyver_laderen_ut_av_berederens_timer(self):
        """Med 2 kW grunnforbruk er det ikke plass til begge i samme
        intervall, og laderen finner andre timer før fristen."""
        vvb, lader = self._loads()
        plan_loads([vvb, lader], self.NOW, None, 5.0, lambda start: 2.0)
        assert not (self._starts(vvb) & self._starts(lader))
        assert lader.over_budget_slots == 0
        assert len(lader.schedule) == 3

    def test_reserve_bare_i_en_time_stenger_bare_den(self):
        vvb, lader = self._loads()
        plan_loads([vvb, lader], self.NOW, None, 5.0)
        felles = sorted(self._starts(vvb) & self._starts(lader))
        stengt = felles[0].hour
        assert any(s.hour != stengt for s in felles)

        vvb, lader = self._loads()
        plan_loads(
            [vvb, lader], self.NOW, None, 5.0,
            lambda start: 2.0 if start.hour == stengt else 0.0,
        )
        sammen = self._starts(vvb) & self._starts(lader)
        assert sammen
        assert all(s.hour != stengt for s in sammen)


class TestLevertTid:
    """Et fast timebehov krymper mens lasten går."""

    START = datetime(2026, 3, 21, 0, 0, tzinfo=TZ)

    def _load(self, states, config=None):
        app = MagicMock()
        app.get_state = MagicMock(side_effect=lambda e, **kw: states.get(e, "unknown"))
        engine = MagicMock(spec=PriceEngine)
        known = make_slots(SAMPLE_PRICES)
        engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in known if slot.end > n and slot.start < d]
            )
        )
        cfg = {
            "name": "VVB", "switch": "switch.vvb", "power_kw": 2.0,
            "hours_needed_entity": "input_number.vvb_timer",
            "deadline_entity": "input_number.vvb_deadline",
        }
        cfg.update(config or {})
        return ScheduledLoad(app, engine, cfg)

    def _run(self, load, states, start, end, step=20):
        """Kjør planleggeren og la bryteren følge planen, som i drift."""
        on_seconds = 0
        t = start
        while t < end:
            load.update_schedule(t)
            on = load.should_be_on(t)
            states["switch.vvb"] = "on" if on else "off"
            if on:
                on_seconds += step
            t += timedelta(seconds=step)
        return on_seconds / 3600.0

    def test_gaar_timene_den_ble_bedt_om_og_ikke_til_fristen(self):
        """Feilen fra natt til 31.12: to timer bedt om, frist kl. 06. Uten
        regnskap velges to nye timer ved hvert tikk, og lasten går fra
        den første planlagte timen og helt fram."""
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off"}
        load = self._load(states)
        hours = self._run(load, states, self.START, self.START + timedelta(hours=6))
        assert abs(hours - 2.0) < 0.05

    def test_gaar_i_de_billigste_timene(self):
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off"}
        load = self._load(states)
        load.update_schedule(self.START)
        planlagt = {s.start.hour for s in load.schedule}
        gikk = set()
        t = self.START
        while t < self.START + timedelta(hours=6):
            load.update_schedule(t)
            on = load.should_be_on(t)
            states["switch.vvb"] = "on" if on else "off"
            if on:
                gikk.add(t.hour)
            t += timedelta(seconds=20)
        assert gikk == planlagt

    def test_nektet_last_har_ikke_levert(self):
        """Vakten holder bryteren av gjennom et planlagt intervall. Det er
        ikke levert, og behovet står."""
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off"}
        load = self._load(states)
        t = self.START
        while t < self.START + timedelta(hours=6):
            load.update_schedule(t)
            t += timedelta(seconds=20)
        assert load.delivered_hours == 0.0

    def test_ny_frist_nullstiller(self):
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off"}
        load = self._load(states)
        self._run(load, states, self.START, self.START + timedelta(hours=6))
        assert load.delivered_hours > 1.9
        load.update_schedule(self.START + timedelta(hours=6, seconds=20))
        assert load.delivered_hours == 0.0
        assert load.hours_needed == 2.0

    def test_hull_mellom_tikk_er_ikke_levert(self):
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "on"}
        load = self._load(states)
        load.update_schedule(self.START)
        load.update_schedule(self.START + timedelta(minutes=30))
        assert load.delivered_hours == 0.0

    def test_sekunder_som_mangler_gir_ikke_et_ekstra_intervall(self):
        """Bryteren slår inn 25 sekunder ut i timen. Resten skal ikke
        rundes opp til en time til."""
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off"}
        load = self._load(states)
        load.delivered_kwh = (1.0 - 25 / 3600) * 2.0
        load._delivered_for = load.get_deadline(self.START)
        assert load.hours_needed == 1.0

    def test_maalt_behov_trekkes_ikke_fra_to_ganger(self):
        """Laderen: behovet leses av ladegraden, som synker av seg selv."""
        states = {
            "input_number.vvb_deadline": "6", "switch.vvb": "on",
            "input_number.maal": "80", "sensor.soc": "70",
        }
        load = self._load(states, {"auto_calc": {
            "target_entity": "input_number.maal", "current_entity": "sensor.soc",
            "power_kw": 2.0, "capacity": 80.0, "unit_type": "percent",
        }})
        need = load.hours_needed
        assert need == 4.0
        load.update_schedule(self.START)
        load.update_schedule(self.START + timedelta(seconds=60))
        load.update_schedule(self.START + timedelta(seconds=120))
        assert load.delivered_hours > 0
        assert load.hours_needed == need

    def test_vedlikehold_uten_maaling_krymper(self):
        """Berederen uten føler: bare vedlikeholdstimene, og de er faste."""
        states = {"input_number.vvb_deadline": "6", "switch.vvb": "off"}
        load = self._load(states, {"auto_calc": {"power_kw": 2.0, "min_hours": 2.0}})
        hours = self._run(load, states, self.START, self.START + timedelta(hours=6))
        assert abs(hours - 2.0) < 0.05


class TestLevertEnergi:
    """Behovet er energi, og levert leses av måleren når den finnes."""

    START = datetime(2026, 3, 21, 0, 0, tzinfo=TZ)

    def _load(self, states, units=None, **extra):
        units = units or {}
        app = MagicMock()

        def get_state(entity, attribute=None, **kw):
            if attribute:
                return units.get(entity)
            return states.get(entity, "unknown")

        app.get_state = MagicMock(side_effect=get_state)
        engine = MagicMock(spec=PriceEngine)
        known = make_slots(SAMPLE_PRICES)
        engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in known if slot.end > n and slot.start < d]
            )
        )
        cfg = {
            "name": "VVB", "switch": "switch.vvb", "power_kw": 2.0,
            "hours_needed_entity": "input_number.vvb_timer",
            "deadline_entity": "input_number.vvb_deadline",
            "energy_entity": "sensor.vvb_kwh",
        }
        cfg.update(extra)
        return ScheduledLoad(app, engine, cfg)

    def _states(self, **extra):
        states = {"input_number.vvb_timer": "2", "input_number.vvb_deadline": "6",
                  "switch.vvb": "off", "sensor.vvb_kwh": "1000.0"}
        states.update(extra)
        return states

    def _run(self, load, states, hours, draw_kw, cap_kwh=None, step=20):
        """Bryteren følger planen, og måleren teller det lasten trekker.
        `cap_kwh`: termostaten slår av når så mye er levert."""
        on_hours = 0.0
        taken = 0.0
        t = self.START
        while t < self.START + timedelta(hours=hours):
            load.update_schedule(t)
            on = load.should_be_on(t)
            states["switch.vvb"] = "on" if on else "off"
            if on:
                on_hours += step / 3600
                if cap_kwh is None or taken < cap_kwh:
                    taken += draw_kw * step / 3600
                    states["sensor.vvb_kwh"] = str(1000.0 + taken)
            t += timedelta(seconds=step)
        return on_hours, taken

    def test_behovet_er_timer_ganger_effekt(self):
        load = self._load(self._states())
        assert load.energy_needed == 4.0
        assert load.hours_needed == 2.0

    def test_levert_foelger_maaleren(self):
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.5"
        load.update_schedule(self.START + timedelta(hours=1))
        assert load.delivered_kwh == 1.5
        assert load.metered
        assert load.energy_needed == 2.5
        assert load.hours_needed == 1.25

    def test_full_effekt_gir_timene_som_ble_bedt_om(self):
        states = self._states()
        load = self._load(states)
        on_hours, taken = self._run(load, states, 6, draw_kw=2.0)
        assert abs(on_hours - 2.0) < 0.05
        assert abs(taken - 4.0) < 0.1

    def test_halv_effekt_gaar_lenger(self):
        """Lasten trekker bare halvparten av merkeeffekten. Energien er
        behovet, så den går videre når de planlagte timene ikke rakk.

        Den rekker ikke alt: planen regner med merkeeffekten, og oppdager
        underskuddet først mens lasten går. De to billigste timene ligger
        sist, og da er det bare én time igjen å ta i bruk."""
        states = self._states()
        load = self._load(states)
        on_hours, taken = self._run(load, states, 6, draw_kw=1.0)
        assert abs(on_hours - 3.0) < 0.05
        assert abs(taken - 3.0) < 0.1

    def test_bryter_paa_uten_forbruk_er_ikke_levert(self):
        """Natt til 31.12: berederen slo seg av på egen termostat. Med
        tidsregnskap ble det bokført som levert."""
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        t = self.START
        for _ in range(90):
            load.update_schedule(t)
            t += timedelta(seconds=20)
        assert load.delivered_kwh == 0.0

    def test_nullstilt_maaler_beholder_det_som_er_bokfoert(self):
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.0"
        load.update_schedule(self.START + timedelta(minutes=30))
        states["sensor.vvb_kwh"] = "0.2"
        load.update_schedule(self.START + timedelta(minutes=30, seconds=20))
        assert load.delivered_kwh == 1.0
        states["sensor.vvb_kwh"] = "0.7"
        load.update_schedule(self.START + timedelta(minutes=45))
        assert abs(load.delivered_kwh - 1.5) < 1e-9

    def test_gal_maalerverdi_er_ikke_levert(self):
        """31.12 kl. 19:56: måleren meldte 22,5 kWh for mye i to minutter
        mens berederen sto av. Det ble bokført som levert, behovet ble null
        og berederen gikk ikke den natta."""
        states = self._states()
        load = self._load(states)
        t = self.START
        load.update_schedule(t)
        planned = load.hours_needed
        states["sensor.vvb_kwh"] = "1022.5"
        t += timedelta(seconds=20)
        load.update_schedule(t)
        assert load.delivered_kwh == 0.0
        assert load.hours_needed == planned
        states["sensor.vvb_kwh"] = "1000.0"
        t += timedelta(seconds=120)
        load.update_schedule(t)
        assert load.delivered_kwh == 0.0
        assert load.hours_needed == planned

    def test_ekte_forbruk_etter_gal_verdi_bokfoeres(self):
        """Regnskapet er like riktig etterpå."""
        states = self._states()
        load = self._load(states)
        t = self.START
        load.update_schedule(t)
        states["sensor.vvb_kwh"] = "1022.5"
        t += timedelta(seconds=20)
        load.update_schedule(t)
        states["sensor.vvb_kwh"] = "1000.0"
        t += timedelta(seconds=120)
        load.update_schedule(t)
        states["switch.vvb"] = "on"
        load.update_schedule(t + timedelta(seconds=20))
        states["sensor.vvb_kwh"] = "1001.0"
        load.update_schedule(t + timedelta(minutes=30))
        assert abs(load.delivered_kwh - 1.0) < 1e-9

    # -- slått på for hånd ------------------------------------------------

    def _wish(self, load, now):
        resolver = MagicMock()
        load.update_schedule(now)
        load.submit(now, resolver)
        return resolver.request.call_args.args[2]

    # Kl. 17: de billigste timene som er igjen ligger sist på kvelden.
    EVENING = datetime(2026, 3, 21, 17, 0, tzinfo=TZ)

    def test_slaatt_paa_for_haand_faar_staa(self):
        """1.1.2027: berederen hadde ikke gått, og bryteren eieren slo på
        ble slått av igjen ved neste tikk."""
        states = self._states()
        load = self._load(states)
        assert self._wish(load, self.EVENING) is False
        states["switch.vvb"] = "on"
        assert self._wish(load, self.EVENING + timedelta(seconds=20)) is True
        assert self._wish(load, self.EVENING + timedelta(hours=2)) is True
        assert load.get_status()["manual_until"] is not None

    def test_kjoeringen_for_haand_tar_slutt(self):
        states = self._states()
        load = self._load(states)
        self._wish(load, self.EVENING)
        states["switch.vvb"] = "on"
        self._wish(load, self.EVENING + timedelta(seconds=20))
        assert self._wish(load, self.EVENING + timedelta(hours=3, minutes=1)) is False
        assert load.manual_until is None

    def test_slaatt_av_for_haand_avslutter(self):
        states = self._states()
        load = self._load(states)
        self._wish(load, self.EVENING)
        states["switch.vvb"] = "on"
        self._wish(load, self.EVENING + timedelta(seconds=20))
        states["switch.vvb"] = "off"
        assert self._wish(load, self.EVENING + timedelta(minutes=10)) is False
        assert load.manual_until is None

    def test_vaar_egen_paaslaaing_er_ikke_for_haand(self):
        """Bryteren står på etter et planlagt intervall til skrivingen har
        nådd den. Det er ikke eieren som har slått på."""
        states = self._states()
        load = self._load(states)
        t = self.START
        on_seen = False
        while t < self.START + timedelta(hours=7):
            wish = self._wish(load, t)
            on_seen = on_seen or wish
            # Bryteren henger ett tikk etter ønsket.
            t += timedelta(seconds=20)
            load.update_schedule(t)
            resolver = MagicMock()
            load.submit(t, resolver)
            states["switch.vvb"] = "on" if wish else "off"
            t += timedelta(seconds=20)
        assert on_seen
        assert load.manual_until is None

    def test_vinduer_over_flere_doegn_faar_ukedag(self):
        from energistyring_load_schedule import PriceSlot as Slot

        load = self._load(self._states())
        a = datetime(2026, 3, 21, 22, 0, tzinfo=TZ)
        b = datetime(2026, 3, 22, 22, 0, tzinfo=TZ)
        load.schedule = [
            Slot(price=1.0, start=a, end=a + timedelta(hours=1)),
            Slot(price=1.0, start=b, end=b + timedelta(hours=1)),
        ]
        assert [v["label"] for v in load.windows()] == [
            "lør 22:00–23:00", "søn 22:00–23:00",
        ]

    # -- over en omstart -------------------------------------------------

    def test_levert_overlever_omstart(self):
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.5"
        t = self.START + timedelta(hours=1)
        load.update_schedule(t)
        saved = load.as_dict(t)

        fresh = self._load(states)
        fresh.restore(saved, t + timedelta(seconds=40))
        fresh.update_schedule(t + timedelta(seconds=60))
        assert fresh.delivered_kwh == 1.5
        assert fresh.energy_needed == 2.5

    def test_forbruk_under_nedetiden_regnes_med(self):
        """Berederen gikk i ti minutter mens Home Assistant startet på nytt."""
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.0"
        t = self.START + timedelta(minutes=30)
        load.update_schedule(t)
        saved = load.as_dict(t)

        states["sensor.vvb_kwh"] = "1001.3"
        back = t + timedelta(minutes=10)
        fresh = self._load(states)
        fresh.restore(saved, back)
        fresh.update_schedule(back)
        assert abs(fresh.delivered_kwh - 1.3) < 1e-9

    def test_ny_frist_etter_omstart_begynner_paa_null(self):
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.5"
        t = self.START + timedelta(hours=1)
        load.update_schedule(t)
        saved = load.as_dict(t)

        fresh = self._load(states)
        later = self.START + timedelta(hours=7)
        fresh.restore(saved, later)
        fresh.update_schedule(later)
        assert fresh.delivered_kwh == 0.0

    def test_kjoering_for_haand_overlever_omstart(self):
        """1.1.2027: en endring i innstillingene lastet integrasjonen på
        nytt, og berederen eieren hadde slått på ble slått av."""
        states = self._states()
        load = self._load(states)
        self._wish(load, self.EVENING)
        states["switch.vvb"] = "on"
        t = self.EVENING + timedelta(seconds=20)
        self._wish(load, t)
        saved = load.as_dict(t)

        fresh = self._load(states)
        fresh.restore(saved, t + timedelta(seconds=30))
        assert self._wish(fresh, t + timedelta(seconds=40)) is True
        assert self._wish(fresh, t + timedelta(hours=3, minutes=1)) is False

    def test_utgaatt_kjoering_for_haand_tas_ikke_opp(self):
        states = self._states()
        load = self._load(states)
        self._wish(load, self.EVENING)
        states["switch.vvb"] = "on"
        t = self.EVENING + timedelta(seconds=20)
        self._wish(load, t)
        saved = load.as_dict(t)

        fresh = self._load(states)
        fresh.restore(saved, t + timedelta(hours=4))
        assert fresh.manual_until is None

    def test_uleselig_lagring_hoppes_over(self):
        load = self._load(self._states())
        load.restore({"delivered_kwh": "tull", "delivered_for": 7}, self.START)
        load.restore("ikke en dict", self.START)
        assert load.delivered_kwh == 0.0
        assert load.manual_until is None

    def test_sprang_mens_lasten_gaar_er_heller_ikke_levert(self):
        """To kilowatt i tjue sekunder er ikke fem kilowattimer."""
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1005.0"
        load.update_schedule(self.START + timedelta(seconds=20))
        assert load.delivered_kwh == 0.0

    def test_maaler_i_wh(self):
        states = self._states(**{"sensor.vvb_kwh": "1000000", "switch.vvb": "on"})
        load = self._load(states, units={"sensor.vvb_kwh": "Wh"})
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1000500"
        load.update_schedule(self.START + timedelta(minutes=30))
        assert abs(load.delivered_kwh - 0.5) < 1e-9

    def test_maaler_som_ikke_svarer_faller_tilbake_paa_tiden(self):
        states = self._states(**{"sensor.vvb_kwh": "unavailable", "switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        load.update_schedule(self.START + timedelta(seconds=60))
        assert not load.metered
        assert abs(load.delivered_kwh - 2.0 * 60 / 3600) < 1e-9

    def test_uten_kjent_effekt_brukes_ikke_maaleren(self):
        """Da regnes det i timer, og kWh fra en måler er en annen enhet."""
        states = self._states()
        load = self._load(states, power_kw=0.0)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1005.0"
        load.update_schedule(self.START + timedelta(seconds=20))
        assert not load.metered
        assert load.hours_needed == 2.0

    def test_status_viser_energien(self):
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.0"
        load.update_schedule(self.START + timedelta(hours=1))
        status = load.get_status()
        assert status["energy_needed_kwh"] == 3.0
        assert status["delivered_kwh"] == 1.0
        assert status["metered"] is True

    def test_maaler_som_henger_etter_gir_ikke_et_ekstra_intervall(self):
        """Måleren meldte for to minutter siden, og lasten går fortsatt.
        Det som er trukket siden regnes med."""
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        states["sensor.vvb_kwh"] = "1001.94"
        now = self.START + timedelta(hours=1)
        load._app.last_reported = lambda entity: now - timedelta(seconds=110)
        load.update_schedule(now)
        assert abs(load.delivered_kwh - (1.94 + 2.0 * 110 / 3600)) < 1e-9
        assert load.hours_needed == 1.0

    def test_stille_maaler_dikter_ikke_opp_energi(self):
        """Berederen har slått seg av selv og måleren har vært stille i
        ti minutter. Ingenting legges til."""
        states = self._states(**{"switch.vvb": "on"})
        load = self._load(states)
        load.update_schedule(self.START)
        now = self.START + timedelta(hours=1)
        load._app.last_reported = lambda entity: now - timedelta(minutes=10)
        load.update_schedule(now)
        assert load.delivered_kwh == 0.0


class TestLastMedTermostat:
    """En bereder skal være varm til fristen, også etter kjøring for hånd.

    2.1.2027: berederen ble fylt for hånd om ettermiddagen dagen før. Det
    ble bokført mot morgenfristen, nattkjøringen ble strøket, og kveldens
    forbruk ble aldri fylt på.
    """

    H = TestLevertEnergi()
    EVENING = datetime(2026, 3, 21, 17, 0, tzinfo=TZ)

    def _manual_fill(self, load, states):
        """Slått på for hånd kl. 17, og 4 kWh går gjennom måleren."""
        resolver = MagicMock()
        t = self.EVENING
        load.update_schedule(t)
        load.submit(t, resolver)
        states["switch.vvb"] = "on"
        t += timedelta(seconds=20)
        load.update_schedule(t)
        load.submit(t, resolver)
        assert load.manual_until is not None
        t += timedelta(hours=2)
        states["sensor.vvb_kwh"] = "1004.0"
        load.update_schedule(t)
        load.submit(t, resolver)
        return t

    def test_kjoering_for_haand_stryker_ikke_oppvarmingen_foer_fristen(self):
        states = self.H._states()
        load = self.H._load(states, thermostat=True)
        self._manual_fill(load, states)
        assert abs(load.delivered_kwh - 4.0) < 0.05
        assert abs(load.manual_kwh - 4.0) < 0.05
        assert abs(load.energy_needed - 4.0) < 0.05
        assert load.schedule

    def test_uten_termostat_teller_kjoering_for_haand(self):
        states = self.H._states()
        load = self.H._load(states)
        self._manual_fill(load, states)
        assert load.energy_needed < 0.05
        assert not load.schedule

    def test_planlagt_kjoering_teller_fortsatt(self):
        """Det planen selv leverer skal trekkes fra, ellers går lasten evig."""
        states = self.H._states()
        load = self.H._load(states, thermostat=True)
        t = self.H.START
        load.update_schedule(t)
        states["switch.vvb"] = "on"
        load.update_schedule(t + timedelta(seconds=20))
        states["sensor.vvb_kwh"] = "1002.0"
        load.update_schedule(t + timedelta(hours=1))
        assert load.manual_kwh == 0.0
        assert abs(load.energy_needed - 2.0) < 0.05

    def test_for_haand_regnskapet_overlever_omstart(self):
        states = self.H._states()
        load = self.H._load(states, thermostat=True)
        t = self._manual_fill(load, states)
        fresh = self.H._load(states, thermostat=True)
        fresh.restore(load.as_dict(t), t + timedelta(seconds=30))
        fresh.update_schedule(t + timedelta(seconds=30))
        assert abs(fresh.manual_kwh - 4.0) < 0.05
        assert abs(fresh.energy_needed - 4.0) < 0.05

    def _flat(self, **extra):
        app = MagicMock()
        states = self.H._states()
        app.get_state = MagicMock(
            side_effect=lambda e, attribute=None, **kw: None
            if attribute else states.get(e, "unknown")
        )
        engine = MagicMock(spec=PriceEngine)
        known = make_slots([0.85] * 24)
        engine.get_available_slots = MagicMock(
            side_effect=lambda n, d, s=None: sorted(
                [slot for slot in known if slot.end > n and slot.start < d]
            )
        )
        cfg = {
            "name": "VVB", "switch": "switch.vvb", "power_kw": 2.0,
            "hours_needed_entity": "input_number.vvb_timer",
            "deadline_entity": "input_number.vvb_deadline",
        }
        cfg.update(extra)
        load = ScheduledLoad(app, engine, cfg)
        load.update_schedule(self.H.START)
        return sorted(s.start.hour for s in load.schedule)

    def test_lik_pris_gir_de_siste_timene_foer_fristen(self):
        assert self._flat(thermostat=True) == [4, 5]

    def test_andre_laster_tar_de_foerste_ved_lik_pris(self):
        """Laderen skal bruke ledig effekt nå, ikke vente."""
        assert self._flat() == [0, 1]


class TestFristMedDatoOgFastpris:
    """Med fastpris er det ingenting å vente på bak horisonten."""

    def test_alt_legges_i_de_kjente_timene(self):
        load, _ = TestFristMedDato()._load("2026-03-25 00:00:00")
        load._price_engine.fixed_active = True

        load.update_schedule(TestFristMedDato.NOW)

        assert len(load.schedule) == 28
