"""Lasttypene: hvilken type en gammel last er, og hvilke felter typen har."""

from energistyring_load_types import (
    LOAD_SUBENTRY_TYPES,
    LOAD_TYPES,
    SUBENTRY_CHARGER,
    SUBENTRY_SWITCH,
    SUBENTRY_THERMOSTAT,
    SUBENTRY_WATER_HEATER,
    TYPE_DOMAIN,
    allowed_fields,
    classify,
    clean_for_type,
    dropped_fields,
)

VVB = {
    "entity": "switch.vvb",
    "priority": 10,
    "enabled": True,
    "power_kw": 2.0,
    "deadline_entity": "input_number.vvb_deadline",
    "demand_min_hours_entity": "input_number.vvb_vedlikehold_timer",
    "demand_persons_entity": "input_number.hytta_antall_personer",
}


class TestKlassifisering:
    def test_klimaentitet_er_termostat(self):
        assert classify({"entity": "climate.vk_stue"}) == SUBENTRY_THERMOSTAT

    def test_bryter_med_behovsfelter_er_bereder(self):
        assert classify(VVB, "10 · VVB") == SUBENTRY_WATER_HEATER

    def test_lader_kjennes_paa_entiteten(self):
        assert classify({"entity": "switch.elbillader"}) == SUBENTRY_CHARGER

    def test_lader_kjennes_paa_navnet(self):
        assert classify({"entity": "switch.fibaro_plug_2"}, "30 · Lader garasje") == (
            SUBENTRY_CHARGER
        )

    def test_alt_annet_er_bryter(self):
        assert classify({"entity": "switch.varmekabel_ute"}, "50 · Ute") == SUBENTRY_SWITCH

    def test_behovsfelter_veier_tyngre_enn_navnet(self):
        """En bereder som tilfeldigvis heter noe med «lader» er fortsatt
        en bereder: det er feltene som styrer den."""
        data = {**VVB, "entity": "switch.vvb_ved_lader"}

        assert classify(data) == SUBENTRY_WATER_HEATER

    def test_tomme_behovsfelter_teller_ikke(self):
        data = {"entity": "switch.pumpe", "demand_persons_entity": ""}

        assert classify(data) == SUBENTRY_SWITCH


class TestFeltene:
    def test_berederen_har_ikke_pristak(self):
        assert "max_price_entity" not in allowed_fields(SUBENTRY_WATER_HEATER)

    def test_lader_og_bryter_har_pristak(self):
        assert "max_price_entity" in allowed_fields(SUBENTRY_CHARGER)
        assert "max_price_entity" in allowed_fields(SUBENTRY_SWITCH)

    def test_termostaten_har_ingen_frist(self):
        assert "deadline_entity" not in allowed_fields(SUBENTRY_THERMOSTAT)

    def test_bare_termostaten_styrer_klima(self):
        assert [t for t in LOAD_TYPES if TYPE_DOMAIN[t] == "climate"] == [
            SUBENTRY_THERMOSTAT
        ]

    def test_den_gamle_typen_regnes_fortsatt_som_last(self):
        assert "load" in LOAD_SUBENTRY_TYPES
        assert set(LOAD_TYPES) < LOAD_SUBENTRY_TYPES


class TestRydding:
    def test_et_pristak_paa_berederen_fjernes(self):
        data = {**VVB, "max_price_entity": "input_number.vvb_makspris"}

        cleaned = clean_for_type(SUBENTRY_WATER_HEATER, data)

        assert "max_price_entity" not in cleaned
        assert dropped_fields(SUBENTRY_WATER_HEATER, data) == ["max_price_entity"]

    def test_resten_av_berederen_er_urort(self):
        assert clean_for_type(SUBENTRY_WATER_HEATER, VVB) == VVB
        assert dropped_fields(SUBENTRY_WATER_HEATER, VVB) == []

    def test_tomme_felter_blir_borte(self):
        data = {"entity": "switch.x", "priority": 5, "deadline_entity": "", "power_entity": None}

        assert clean_for_type(SUBENTRY_SWITCH, data) == {"entity": "switch.x", "priority": 5}

    def test_falsk_og_null_er_verdier_ikke_tomme(self):
        """«Med i trappa: nei» er et svar, ikke et tomt felt."""
        data = {"entity": "climate.x", "enabled": False, "external_setpoint": False}

        assert clean_for_type(SUBENTRY_THERMOSTAT, data) == data

    def test_en_termostat_mister_ingen_varmefelter(self):
        data = {
            "entity": "climate.vk_bad",
            "priority": 60,
            "enabled": True,
            "power_kw": 1.2,
            "setpoint_entity": "input_number.bad_sp",
            "reduce_degrees": 3.0,
            "min_temp": 10.0,
            "temp_entity": "sensor.bad_temperatur",
            "external_setpoint": True,
        }

        assert clean_for_type(SUBENTRY_THERMOSTAT, data) == data


class TestLaderen:
    LADER = {
        "entity": "switch.ladet",
        "priority": 49,
        "deadline_entity": "input_number.lader_deadline",
        "demand_target_entity": "input_number.lader_maal_soc",
        "demand_current_entity": "sensor.bil_ladegrad",
        "demand_capacity_entity": "input_number.lader_batteri_kwh",
    }

    def test_laderen_har_ladegrad_og_kapasitet(self):
        fields = allowed_fields(SUBENTRY_CHARGER)

        assert {
            "demand_target_entity",
            "demand_current_entity",
            "demand_capacity_entity",
        } <= set(fields)

    def test_ladegraden_overlever_ryddingen(self):
        assert clean_for_type(SUBENTRY_CHARGER, self.LADER) == self.LADER

    def test_kapasitet_gjoer_en_bryter_til_lader_ikke_bereder(self):
        """SP og MV deles med berederen. Kapasiteten har bare et batteri."""
        data = {**self.LADER, "entity": "switch.fibaro_plug_2"}

        assert classify(data) == SUBENTRY_CHARGER

    def test_berederen_har_ikke_kapasitet(self):
        assert "demand_capacity_entity" not in allowed_fields(SUBENTRY_WATER_HEATER)

    def test_laderen_har_ikke_personer(self):
        assert "demand_persons_entity" not in allowed_fields(SUBENTRY_CHARGER)
