"""Hendelsene og køen de venter i."""

from datetime import datetime, timedelta, timezone

from energistyring_events import EventLog, HourBook, RunTracker, utc_iso

TZ = timezone(timedelta(hours=1))
T0 = datetime(2026, 12, 31, 4, 0, tzinfo=TZ)


class TestEventLog:
    def test_hendelsen_har_fast_form(self):
        log = EventLog(instance="hytta", version="1.14.0")
        event = log.emit("hour_closed", T0, {"kwh": 3.7})
        assert event["type"] == "hour_closed"
        assert event["ts"] == "2026-12-31T03:00:00+00:00"
        assert event["instance"] == "hytta"
        assert event["version"] == "1.14.0"
        assert event["data"] == {"kwh": 3.7}
        assert len(event["id"]) == 32

    def test_hver_hendelse_har_sin_egen_id(self):
        log = EventLog()
        ids = {log.emit("x", T0, {})["id"] for _ in range(50)}
        assert len(ids) == 50

    def test_venter_til_den_er_levert(self):
        log = EventLog()
        a = log.emit("x", T0, {})
        b = log.emit("x", T0, {})
        log.delivered({a["id"]})
        assert [e["id"] for e in log.pending] == [b["id"]]

    def test_full_koe_slipper_de_eldste(self):
        log = EventLog(capacity=3)
        events = [log.emit("x", T0, {"n": n}) for n in range(5)]
        assert [e["data"]["n"] for e in log.pending] == [2, 3, 4]
        assert log.dropped == 2
        assert log.last == events[-1]

    def test_lagret_koe_kommer_foerst(self):
        old = EventLog()
        saved = [old.emit("x", T0, {"n": 1}), old.emit("x", T0, {"n": 2})]
        log = EventLog()
        new = log.emit("x", T0, {"n": 3})
        log.restore(saved)
        assert [e["data"]["n"] for e in log.pending] == [1, 2, 3]
        log.restore(saved + [new])
        assert len(log.pending) == 3

    def test_soeppel_i_lageret_forkastes(self):
        log = EventLog()
        for bad in (None, "x", {}, [1, "to", {"id": "a"}]):
            log.restore(bad)
        assert log.pending == []


class TestHourBook:
    def test_summerer_per_last(self):
        book = HourBook()
        t = T0
        for _ in range(181):
            book.add(t, {"VVB": 1.87, "Lader": 1.4})
            t += timedelta(seconds=20)
        done = book.close()
        assert abs(done["VVB"] - 1.87) < 0.01
        assert abs(done["Lader"] - 1.4) < 0.01
        assert book.close() == {}

    def test_hull_er_ikke_forbruk(self):
        book = HourBook()
        book.add(T0, {"VVB": 2.0})
        book.add(T0 + timedelta(minutes=30), {"VVB": 2.0})
        assert book.close() == {}


class TestRunTracker:
    def _run(self, tracker, minutes, meter_start=None, meter_rate=0.0, rate=2.0):
        t = T0
        reading = meter_start
        tracker.update(t, "switch.vvb", "VVB", True, reading, rate, "plan")
        for _ in range(minutes * 3):
            t += timedelta(seconds=20)
            if reading is not None:
                reading += meter_rate * 20 / 3600
            assert tracker.update(t, "switch.vvb", "VVB", True, reading, rate, "plan") is None
        t += timedelta(seconds=20)
        return tracker.update(t, "switch.vvb", "VVB", False, reading, rate, "plan"), t

    def test_ingen_kjoering_ingen_hendelse(self):
        tracker = RunTracker()
        assert tracker.update(T0, "switch.vvb", "VVB", False, None, 2.0, "plan") is None

    def test_energien_leses_av_maaleren(self):
        run, end = self._run(RunTracker(), 60, meter_start=1310.0, meter_rate=1.86)
        assert run["metered"] is True
        assert abs(run["kwh"] - 1.86) < 0.01
        assert run["started"] == utc_iso(T0)
        assert run["ended"] == utc_iso(end)
        assert abs(run["minutes"] - 60.3) < 0.1

    def test_uten_maaler_regnes_effekt_ganger_tid(self):
        run, _ = self._run(RunTracker(), 30)
        assert run["metered"] is False
        assert abs(run["kwh"] - 1.0) < 0.02

    def test_bereder_som_slo_seg_av_selv_viser_det_maaleren_sier(self):
        """Bryteren sto på en time, men termostaten kuttet: null kWh."""
        run, _ = self._run(RunTracker(), 60, meter_start=1314.1, meter_rate=0.0)
        assert run["metered"] is True
        assert run["kwh"] == 0.0

    def test_aarsak_ved_start_og_slutt(self):
        tracker = RunTracker()
        tracker.update(T0, "switch.vvb", "VVB", True, None, 2.0, "plan")
        t = T0 + timedelta(seconds=20)
        run = tracker.update(t, "switch.vvb", "VVB", False, None, 2.0, "vakt")
        assert run["cause"] == "plan"
        assert run["ended_by"] == "vakt"

    def test_maaler_som_kommer_til_underveis(self):
        tracker = RunTracker()
        tracker.update(T0, "switch.vvb", "VVB", True, None, 2.0, "plan")
        tracker.update(T0 + timedelta(seconds=20), "switch.vvb", "VVB", True, 100.0, 2.0, "plan")
        tracker.update(T0 + timedelta(seconds=40), "switch.vvb", "VVB", True, 100.5, 2.0, "plan")
        run = tracker.update(T0 + timedelta(seconds=60), "switch.vvb", "VVB", False, None, 2.0, "plan")
        assert run["metered"] is True
        assert run["kwh"] == 0.5

    def test_to_laster_holdes_fra_hverandre(self):
        tracker = RunTracker()
        tracker.update(T0, "switch.vvb", "VVB", True, None, 2.0, "plan")
        tracker.update(T0, "switch.ladet", "Lader", True, None, 1.4, "plan")
        t = T0 + timedelta(seconds=20)
        assert tracker.update(t, "switch.ladet", "Lader", True, None, 1.4, "plan") is None
        run = tracker.update(t, "switch.vvb", "VVB", False, None, 2.0, "plan")
        assert run["load"] == "VVB"
