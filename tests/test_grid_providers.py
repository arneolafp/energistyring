"""Nettselskapenes API-er: tolking av svaret, og hva som skjer når det svikter."""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from energistyring_grid_providers import (
    ELVIA_URL,
    MAX_HISTORY_DAYS,
    PROVIDERS,
    ProviderError,
    chunks,
    history_start,
    hold_back_from,
    parse_elvia_unverified,
    statistic_rows,
    fetch_elvia,
    parse_elvia_contract_start,
    parse_elvia_hours,
)

TZ = timezone(timedelta(hours=1))
POINT = "707057500000000001"


def _row(hour: int, value: float, **extra) -> dict:
    start = datetime(2026, 12, 10, hour, tzinfo=TZ)
    return {
        "startTime": start.isoformat(),
        "endTime": (start + timedelta(hours=1)).isoformat(),
        "value": value,
        "uom": "kWh",
        "production": False,
        **extra,
    }


def _payload(*rows: dict, point: str = POINT) -> dict:
    return {
        "meteringpoints": [
            {"meteringPointId": point, "metervalue": {"timeSeries": list(rows)}}
        ]
    }


class _Response:
    def __init__(self, status: int, payload=None, text: str = "") -> None:
        self.status, self._payload, self._text = status, payload, text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return self._text


class _Session:
    """Svarer med responsene i rekkefølge; den siste gjentas."""

    def __init__(self, *responses: _Response) -> None:
        self.responses = list(responses)
        self.calls: list[tuple[str, dict, dict]] = []

    def get(self, url, params=None, headers=None):
        self.calls.append((url, params, headers))
        index = min(len(self.calls), len(self.responses)) - 1
        return self.responses[index]


def _fetch(session, **kwargs):
    start = datetime(2026, 12, 1, tzinfo=TZ)
    end = datetime(2026, 12, 30, 14, tzinfo=TZ)
    return asyncio.run(fetch_elvia(session, " hemmelig ", start, end, **kwargs))


class TestElviaTolking:
    def test_timene_leses_med_starttid_og_kwh(self):
        hours = parse_elvia_hours(_payload(_row(18, 5.1), _row(19, 4.2)))

        assert hours == [
            (datetime(2026, 12, 10, 18, tzinfo=TZ), 5.1),
            (datetime(2026, 12, 10, 19, tzinfo=TZ), 4.2),
        ]

    def test_produksjon_teller_ikke(self):
        hours = parse_elvia_hours(_payload(_row(12, 3.0, production=True), _row(13, 2.0)))

        assert [kwh for _, kwh in hours] == [2.0]

    def test_rader_uten_verdi_hoppes_over(self):
        hours = parse_elvia_hours(_payload(_row(1, 1.0), {"startTime": None, "value": 2}))

        assert len(hours) == 1

    def test_oppgitt_maalepunkt_velges(self):
        payload = _payload(_row(8, 9.9), point="111")
        payload["meteringpoints"].append(
            {"meteringPointId": POINT, "metervalue": {"timeSeries": [_row(8, 1.5)]}}
        )

        assert parse_elvia_hours(payload, POINT) == [
            (datetime(2026, 12, 10, 8, tzinfo=TZ), 1.5)
        ]

    def test_ukjent_maalepunkt_sier_fra(self):
        with pytest.raises(ProviderError, match="målepunkt 999"):
            parse_elvia_hours(_payload(_row(8, 1.0)), "999")

    def test_uventet_svar_sier_hva_som_kom(self):
        """Formen er ikke kontrollert mot Elvia. Stemmer den ikke, skal
        feilen vise nøklene som faktisk kom, ikke bare at noe gikk galt."""
        with pytest.raises(ProviderError, match="noe_annet"):
            parse_elvia_hours({"noe_annet": []})

    def test_maalepunkt_uten_timer_gir_tom_liste(self):
        assert parse_elvia_hours(_payload()) == []

    def test_time_uten_starttid_regnes_fra_sluttiden(self):
        """Dokumentasjonen krever endTime, ikke startTime."""
        row = _row(18, 5.1)
        del row["startTime"]

        assert parse_elvia_hours(_payload(row)) == [
            (datetime(2026, 12, 10, 18, tzinfo=TZ), 5.1)
        ]

    def test_kontraktstart_leses_naar_den_finnes(self):
        payload = _payload()
        payload["meteringpoints"][0]["customerContract"] = {
            "startTime": "2026-12-12T00:00:00+01:00"
        }

        assert parse_elvia_contract_start(payload) == datetime(2026, 12, 12, tzinfo=TZ)
        assert parse_elvia_contract_start(_payload()) is None


class TestElviaHenting:
    def test_spoer_med_token_og_tidsrom(self):
        session = _Session(_Response(200, _payload(_row(18, 5.1))))

        hours = _fetch(session)

        url, params, headers = session.calls[0]
        assert url == ELVIA_URL
        assert params == {
            "StartTime": "2026-12-01T00:00:00+01:00",
            "EndTime": "2026-12-30T14:00:00+01:00",
        }
        assert headers == {"Authorization": "Bearer hemmelig"}
        assert len(hours.hours) == 1

    def test_maalepunkt_sendes_med_naar_det_er_oppgitt(self):
        session = _Session(_Response(200, _payload(_row(18, 5.1))))

        _fetch(session, metering_point=POINT)

        assert session.calls[0][1]["MeteringPointIds"] == POINT

    def test_avvisning_gjengir_det_elvia_svarte(self):
        """En 401 er ikke alltid feil token. Home Assistants egen
        Elvia-integrasjon meldte «Authentication failed» på dette svaret."""
        session = _Session(
            _Response(401, text="Query time range is outside of customer contract")
        )

        with pytest.raises(ProviderError, match="401: Query time range is outside"):
            _fetch(session)

    def test_ungt_kundeforhold_hentes_fra_kontraktstart(self):
        """Måleren ble overtatt 12. desember. «Hele måneden» avvises, men
        den siste timen går, og svaret sier når kundeforholdet begynte."""
        outside = _Response(
            401, text="Query time range is outside of customer contract"
        )
        probe = _payload()
        probe["meteringpoints"][0]["customerContract"] = {
            "startTime": "2026-12-12T00:00:00+01:00"
        }
        session = _Session(
            outside, _Response(200, probe), _Response(200, _payload(_row(18, 5.1)))
        )

        hours = _fetch(session)

        starts = [call[1]["StartTime"] for call in session.calls]
        assert starts == [
            "2026-12-01T00:00:00+01:00",
            "2026-12-30T13:00:00+01:00",
            "2026-12-12T00:00:00+01:00",
        ]
        assert [kwh for _, kwh in hours.hours] == [5.1]

    def test_galt_token_proever_ikke_paa_nytt(self):
        session = _Session(_Response(401, text="Unauthorized"))

        with pytest.raises(ProviderError, match="401: Unauthorized"):
            _fetch(session)

        assert len(session.calls) == 1

    def test_tokenet_staar_ikke_i_feilmeldingen(self):
        session = _Session(_Response(403, text="Forbidden"))

        with pytest.raises(ProviderError) as err:
            _fetch(session)

        assert "hemmelig" not in str(err.value)


def test_elvia_er_registrert():
    assert PROVIDERS["elvia"].name == "Elvia"
    assert PROVIDERS["elvia"].fetch is fetch_elvia


class TestSvaretSomHelhet:
    def test_kontraktstart_og_ukvalitetssikrede_timer_foelger_med(self):
        payload = _payload(_row(18, 5.1), _row(19, 4.2, verified=False))
        payload["meteringpoints"][0]["customerContract"] = {
            "startTime": "2025-04-14T00:00:00+02:00"
        }
        session = _Session(_Response(200, payload))

        data = _fetch(session)

        assert data.available_from == datetime(
            2025, 4, 14, tzinfo=timezone(timedelta(hours=2))
        )
        assert data.unverified == (datetime(2026, 12, 10, 19, tzinfo=TZ),)

    def test_kvalitetssikrede_timer_er_ikke_paa_lista(self):
        assert parse_elvia_unverified(_payload(_row(18, 5.1, verified=True))) == ()


class TestHistorikken:
    NOW = datetime(2026, 12, 30, 14, tzinfo=TZ)

    def _hours(self, *pairs):
        return [(datetime(2026, 12, 10, h, tzinfo=TZ), kwh) for h, kwh in pairs]

    def test_hentes_fra_kundeforholdet_begynte(self):
        start = datetime(2025, 4, 14, tzinfo=timezone(timedelta(hours=2)))

        assert history_start(start, self.NOW) == start

    def test_aldri_lenger_tilbake_enn_nettselskapet_tillater(self):
        start = datetime(2015, 1, 1, tzinfo=TZ)

        assert history_start(start, self.NOW) == self.NOW - timedelta(
            days=MAX_HISTORY_DAYS
        )

    def test_uten_kjent_start_gjettes_det_ikke(self):
        assert history_start(None, self.NOW) is None

    def test_tidsrommet_deles_i_biter_paa_hoeyst_ett_aar(self):
        start = datetime(2025, 4, 14, tzinfo=TZ)
        end = datetime(2026, 12, 1, tzinfo=TZ)

        pieces = chunks(start, end)

        assert len(pieces) == 2
        assert pieces[0][0] == start and pieces[-1][1] == end
        assert pieces[0][1] == pieces[1][0]
        assert all(stop - begin <= timedelta(days=365) for begin, stop in pieces)

    def test_radene_baerer_en_loepende_sum(self):
        rows = statistic_rows(self._hours((18, 2.0), (19, 3.0)), None, 0.0)

        assert [(kwh, total) for _, kwh, total in rows] == [(2.0, 2.0), (3.0, 5.0)]

    def test_summen_fortsetter_der_den_slapp(self):
        after = datetime(2026, 12, 10, 18, tzinfo=TZ)

        rows = statistic_rows(self._hours((18, 2.0), (19, 3.0)), after, 100.0)

        assert [(kwh, total) for _, kwh, total in rows] == [(3.0, 103.0)]

    def test_samme_time_to_ganger_telles_en_gang(self):
        """Månedens timer og en eldre bit kan overlappe i skjøten."""
        rows = statistic_rows(self._hours((18, 2.0), (18, 2.0), (19, 3.0)), None, 0.0)

        assert rows[-1][2] == 5.0

    def test_radene_sorteres_uansett_rekkefoelge_inn(self):
        rows = statistic_rows(self._hours((19, 3.0), (18, 2.0)), None, 0.0)

        assert [kwh for _, kwh, _ in rows] == [2.0, 3.0]

    def test_stopper_foer_foerste_ferske_ukvalitetssikrede_time(self):
        hold = datetime(2026, 12, 10, 19, tzinfo=TZ)

        rows = statistic_rows(
            self._hours((18, 2.0), (19, 3.0), (20, 4.0)), None, 0.0, hold
        )

        assert [kwh for _, kwh, _ in rows] == [2.0]

    def test_ferske_ukvalitetssikrede_timer_holdes_tilbake(self):
        fresh = datetime(2026, 12, 29, 10, tzinfo=TZ)

        assert hold_back_from((fresh,), self.NOW) == fresh

    def test_gamle_ukvalitetssikrede_timer_stopper_ikke_historikken(self):
        """En time som aldri blir kvalitetssikret skal ikke fryse alt."""
        old = datetime(2025, 6, 1, 10, tzinfo=TZ)

        assert hold_back_from((old,), self.NOW) is None

    def test_timer_som_ikke_starter_paa_hel_time_tas_ikke(self):
        odd = [(datetime(2026, 12, 10, 18, 30, tzinfo=TZ), 2.0)]

        assert statistic_rows(odd, None, 0.0) == []
