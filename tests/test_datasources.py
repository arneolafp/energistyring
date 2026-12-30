"""Datagrunnlaget: reglene som følger kilden, og skjemaets seksjoner."""

from energistyring_datasources import (
    ROLE_GRID,
    ROLE_METER,
    ImportSource,
    Reading,
    absorb_readings,
    flatten_sections,
    import_sources,
    split_token,
)
from energistyring_metering import DayPeak, MonthlyPeaks

HAN = "sensor.han_energi"
ELVIA = "sensor.elvia_forbruk"


def _peak(kwh: float, hour: int = 18) -> DayPeak:
    return DayPeak(kwh=kwh, hour=hour, suspect=False)


def _kwh(peaks: MonthlyPeaks, day: str) -> float:
    return peaks.as_dict()[day]["kwh"]


class TestKildene:
    def test_ingen_kilder_er_en_gyldig_installasjon(self):
        assert import_sources({"power_source": "sensor.effekt"}) == ()

    def test_egen_maaler_forskyves_og_faar_bare_heve(self):
        (source,) = import_sources({"meter_energy_entity": HAN})

        assert source == ImportSource(HAN, -1, False, ROLE_METER)

    def test_nettselskapet_er_fasit_uten_forskyvning(self):
        (source,) = import_sources({"grid_energy_entity": ELVIA})

        assert source == ImportSource(ELVIA, 0, True, ROLE_GRID)

    def test_nettselskapet_er_valgfritt(self):
        """Ikke alle har API-tilgang. Egen måler alene skal være nok."""
        sources = import_sources({"meter_energy_entity": HAN})

        assert [s.role for s in sources] == [ROLE_METER]

    def test_nettselskapet_tas_inn_sist(self):
        sources = import_sources(
            {"grid_energy_entity": ELVIA, "meter_energy_entity": HAN}
        )

        assert [s.role for s in sources] == [ROLE_METER, ROLE_GRID]


class TestInntaket:
    def _sources(self):
        return import_sources(
            {"meter_energy_entity": HAN, "grid_energy_entity": ELVIA}
        )

    def test_nettselskapet_retter_ned_en_tapt_avlesning(self):
        """HAN mistet en avlesning og slo to timer sammen til 9,4 kWh.
        Nettselskapet har det riktige tallet, og det er lavere."""
        han, elvia = self._sources()
        peaks = MonthlyPeaks()

        absorb_readings(
            peaks,
            [
                Reading(han, {"2026-12-10": _peak(9.4)}),
                Reading(elvia, {"2026-12-10": _peak(5.1)}, frozenset({"2026-12-10"})),
            ],
        )

        assert _kwh(peaks, "2026-12-10") == 5.1

    def test_egen_maaler_loefter_ikke_rettingen_tilbake(self):
        """Importen går hver time. Neste runde må ende samme sted, ellers
        ville HAN-tallet vunnet annenhver gang."""
        han, elvia = self._sources()
        peaks = MonthlyPeaks()
        readings = [
            Reading(han, {"2026-12-10": _peak(9.4)}),
            Reading(elvia, {"2026-12-10": _peak(5.1)}, frozenset({"2026-12-10"})),
        ]

        absorb_readings(peaks, readings)
        absorb_readings(peaks, readings)

        assert _kwh(peaks, "2026-12-10") == 5.1

    def test_halvferdig_doegn_fra_nettselskapet_senker_ingenting(self):
        han, elvia = self._sources()
        peaks = MonthlyPeaks()

        absorb_readings(
            peaks,
            [
                Reading(han, {"2026-12-11": _peak(6.0)}),
                # Publiseringen er halvveis: døgnet er ikke blant de ferdige.
                Reading(elvia, {"2026-12-11": _peak(2.0)}, frozenset()),
            ],
        )

        assert _kwh(peaks, "2026-12-11") == 6.0

    def test_egen_maaler_alene_senker_aldri_en_maalt_topp(self):
        (han,) = import_sources({"meter_energy_entity": HAN})
        peaks = MonthlyPeaks()
        peaks.absorb({"2026-12-12": _peak(7.0)})

        absorb_readings(
            peaks, [Reading(han, {"2026-12-12": _peak(4.0)}, frozenset({"2026-12-12"}))]
        )

        assert _kwh(peaks, "2026-12-12") == 7.0

    def test_egen_maaler_fyller_hull_etter_nedetid(self):
        (han,) = import_sources({"meter_energy_entity": HAN})
        peaks = MonthlyPeaks()

        taken = absorb_readings(peaks, [Reading(han, {"2026-12-13": _peak(3.3)})])

        assert _kwh(peaks, "2026-12-13") == 3.3
        assert taken == {HAN: 1}


class TestSeksjonene:
    def test_seksjonene_flates_ut_foer_lagring(self):
        nested = {
            "sources": {"power_source": "sensor.effekt", "price_entity": "sensor.pris"},
            "tariff": {"tariff_day_rate": 0.464},
            "guard": {"interval": 20},
        }

        assert flatten_sections(nested) == {
            "power_source": "sensor.effekt",
            "price_entity": "sensor.pris",
            "tariff_day_rate": 0.464,
            "interval": 20,
        }

    def test_flat_inndata_gaar_uendret_gjennom(self):
        """Verktøy som sender den gamle formen skal fortsatt virke."""
        flat = {"power_source": "sensor.effekt", "interval": 20}

        assert flatten_sections(flat) == flat

    def test_toemt_valgfritt_felt_forsvinner(self):
        """Står nettselskapet tomt, uteblir nøkkelen — og kilden med den."""
        flat = flatten_sections({"sources": {"power_source": "sensor.effekt"}})

        assert import_sources(flat) == ()


class TestTokenet:
    def test_tokenet_skilles_fra_innstillingene(self):
        options, token = split_token(
            {"grid_provider": "elvia", "grid_token": " abc ", "interval": 20}, None
        )

        assert options == {"grid_provider": "elvia", "interval": 20}
        assert token == "abc"

    def test_tomt_felt_beholder_det_som_er_lagret(self):
        """Skjemaet viser aldri tokenet tilbake, så tomt kan ikke bety slett."""
        _, token = split_token({"grid_provider": "elvia"}, "lagret")

        assert token == "lagret"

    def test_nytt_token_erstatter_det_gamle(self):
        _, token = split_token({"grid_provider": "elvia", "grid_token": "nytt"}, "gammelt")

        assert token == "nytt"

    def test_aa_velge_bort_nettselskapet_sletter_tokenet(self):
        _, token = split_token({"grid_provider": "none", "grid_token": "abc"}, "lagret")

        assert token is None

    def test_uten_valgt_nettselskap_lagres_ingen_token(self):
        _, token = split_token({"power_source": "sensor.effekt"}, "lagret")

        assert token is None
