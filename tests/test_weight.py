"""Weigh-in sync against a fake Garmin, plus the real library's FIT encoding."""
import datetime as dt, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fake_sparky, fixtures
import sparky2garmin as s2g


class FakeGarmin:
    def __init__(self):
        self.days = {"2026-11-28": [{"weight": 91200.0, "samplePk": 1}]}  # already there (from the scale/Garmin)
        self.added, self.deleted, self.pk = [], [], 100
    def get_daily_weigh_ins(self, day):
        return {"dateWeightList": self.days.get(day, [])}
    def add_body_composition(self, timestamp, weight, **kw):
        self.pk += 1
        self.added.append((timestamp, weight, kw))
        self.days.setdefault(timestamp[:10], []).append({"weight": weight * 1000, "samplePk": self.pk})
    def delete_weigh_in(self, pk, day):
        self.deleted.append(pk)
        self.days[day] = [w for w in self.days[day] if w["samplePk"] != pk]


class FixedDate(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return dt.datetime(2026, 11, 30, 12, tzinfo=tz)


def run():
    with tempfile.TemporaryDirectory() as tmp:
        srv = fake_sparky.start()
        os.environ.update(SPARKY_URL=f"http://127.0.0.1:{srv.server_port}", SPARKY_API_KEY="testkey", DATA_DIR=tmp, TIMEZONE="")
        api = FakeGarmin()
        s2g.garmin_client = lambda cfg, interactive=False: api
        s2g.dt.datetime = FixedDate

        assert s2g.main(["weight"]) == 0
        assert len(api.added) == 1, api.added          # 28/11 already on Garmin, 27/11 has no weight
        ts, w, kw = api.added[0]
        print(api.added[0])
        assert ts == "2026-11-29T13:05:00" and abs(w - 90.72) < 0.001          # 12:05 UTC = 13:05 Paris
        assert abs(kw["percent_fat"] - 18.4) < 0.001 and abs(kw["basal_met"] - 1850) < 0.01 and abs(kw["bmi"] - 28.0) < 0.01
        assert s2g.main(["weight"]) == 0 and len(api.added) == 1      # idempotent

        fixtures.CHECK_INS[0]["weight"] = 90.1                         # corrected in Sparky
        assert s2g.main(["weight"]) == 0
        assert api.deleted == [101] and abs(api.added[-1][1] - 90.1) < 0.001
        assert [round(x["weight"]) for x in api.days["2026-11-29"]] == [90100]

    # The real library builds a weight FIT file: decode what it would upload.
    from garminconnect import Garmin
    from garmin_fit_sdk import Decoder, Stream
    g = Garmin()
    captured = {}
    class C:
        def post(self, *a, files=None, **k):
            captured["fit"] = files["file"][1]; return {}
    g.client = C()
    g._localize = lambda d: d.replace(tzinfo=dt.timezone(dt.timedelta(hours=1)))
    values = s2g.weigh_in_values({"weight": 90.718474, "body_fat_percentage": 18.4, "body_water_percentage": 55.1,
                                  "bone_mass_kg": 3.4, "muscle_mass_kg": 70.2, "bmr": 1850, "height": 180})
    g.add_body_composition("2026-11-29T13:05:00", **s2g._fit_safe(values))
    msgs, errors = Decoder(Stream.from_byte_array(bytearray(captured["fit"]))).read()
    assert not errors, errors
    ws = msgs["weight_scale_mesgs"][0]
    print({k: ws[k] for k in ("timestamp", "weight", "percent_fat", "percent_hydration", "bone_mass", "muscle_mass", "basal_met", "bmi")})
    assert abs(ws["weight"] - 90.72) < 0.001 and abs(ws["percent_fat"] - 18.4) < 0.001 and abs(ws["basal_met"] - 1850) < 1
    print("WEIGHT OK")


if __name__ == "__main__":
    run()
