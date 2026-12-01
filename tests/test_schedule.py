"""Schedule sync against a fake Garmin client (no network)."""
import datetime as dt, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fake_sparky, fixtures
import sparky2garmin as s2g


class FakeGarmin:
    def __init__(self):
        self.workouts, self.schedules, self.next_id = {}, {}, 1000
    def upload_workout(self, w):
        self.next_id += 1; self.workouts[self.next_id] = w; return {"workoutId": self.next_id}
    def update_workout(self, wid, w):
        self.workouts[wid] = w
    def schedule_workout(self, wid, date):
        self.next_id += 1; self.schedules[self.next_id] = (date, wid); return {"workoutScheduleId": self.next_id}
    def unschedule_workout(self, sid):
        del self.schedules[sid]


class FixedDate(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return dt.datetime(2026, 11, 30, 12, tzinfo=tz)  # a Monday


def run():
    with tempfile.TemporaryDirectory() as tmp:
        srv = fake_sparky.start()
        os.environ.update(SPARKY_URL=f"http://127.0.0.1:{srv.server_port}", SPARKY_API_KEY="testkey", DATA_DIR=tmp, TIMEZONE="")
        api = FakeGarmin()
        s2g.garmin_client = lambda cfg, interactive=False: api
        s2g.dt.datetime = FixedDate

        assert s2g.main(["workouts"]) == 0           # syncs own preset 3 only
        assert len(api.workouts) == 1
        assert s2g.main(["schedule", "--days", "13"]) == 0   # Mon 30/11 .. Sun 13/12
        dates = sorted((d, api.workouts[w]["workoutName"]) for d, w in api.schedules.values())
        print(dates)
        # Mondays: Push Day; Wednesdays: Public preset (sent on demand); Fridays: built "Jambes"
        assert [d for d, n in dates if n == "Push Day"] == ["2026-11-30", "2026-12-07"]
        assert [d for d, n in dates if n == "Public preset"] == ["2026-12-02", "2026-12-09"]
        assert [d for d, n in dates if n == "Jambes"] == ["2026-12-04", "2026-12-11"]
        jambes = next(w for w in api.workouts.values() if w["workoutName"] == "Jambes")
        steps = jambes["workoutSegments"][0]["workoutSteps"]
        assert steps[0]["type"] == "RepeatGroupDTO" and steps[0]["numberOfIterations"] == 2
        n_workouts = len(api.workouts)

        # Idempotent: second run changes nothing.
        before = dict(api.schedules)
        assert s2g.main(["schedule", "--days", "13"]) == 0
        assert api.schedules == before and len(api.workouts) == n_workouts

        # Plan change: Push Day moves from Monday to Tuesday.
        fixtures.PLANS[0]["assignments"][0]["day_of_week"] = 2
        assert s2g.main(["schedule", "--days", "13"]) == 0
        push = sorted(d for d, w in api.schedules.values() if api.workouts[w]["workoutName"] == "Push Day")
        assert push == ["2026-12-01", "2026-12-08"], push
        assert len(api.schedules) == 6
    print("SCHEDULE OK")


if __name__ == "__main__":
    run()
