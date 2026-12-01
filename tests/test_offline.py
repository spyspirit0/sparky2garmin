"""Offline end-to-end checks: fake Sparky API -> plan -> FIT (decoded back) / workout JSON."""
import datetime as dt, os, sys, tempfile
from pathlib import Path
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent))
import fake_sparky
import sparky2garmin as s2g
from garmin_fit_sdk import Decoder, Stream

def make_cfg(tmp):
    srv = fake_sparky.start()
    os.environ.update(SPARKY_URL=f"http://127.0.0.1:{srv.server_port}", SPARKY_API_KEY="testkey",
                      DATA_DIR=tmp, TIMEZONE="")
    return s2g.Config.from_env()

def test_all():
    with tempfile.TemporaryDirectory() as tmp:
        cfg = make_cfg(tmp)
        sparky = s2g.SparkyClient(cfg)
        assert s2g.resolve_timezone(cfg, sparky) == "Europe/Paris"
        assert cfg.weight_unit == "lb"
        sessions = sparky.sessions_since(dt.date(2026, 11, 1))
        assert len(sessions) == 5
        mapper = s2g.ExerciseMapper(cfg.exercise_map_path)
        now = dt.datetime(2026, 11, 30, tzinfo=dt.timezone.utc)
        planned, skipped = s2g.Planner(cfg, cfg.timezone, mapper, now=now).plan(sessions)
        keys = {p.key for p in planned}
        assert keys == {"preset-p-1", "preset-p-2", "individual-i-1"}, keys
        assert any("garmin" in r for r in skipped) and any("non terminée" in r for r in skipped)

        push = next(p for p in planned if p.key == "preset-p-1")
        assert push.health_type == "strength_training" and len(push.sets) == 6
        assert push.start == dt.datetime(2026, 11, 28, 18, 0, tzinfo=dt.timezone.utc)
        assert push.calories == 210
        bench = push.sets[0].garmin
        print("bench ->", bench)
        assert bench.category == "BENCH_PRESS" and bench.exercise == "BARBELL_BENCH_PRESS"

        legs = next(p for p in planned if p.key == "preset-p-2")
        # entry_time 07:30 Paris -> 06:30 UTC, 40 min long
        assert legs.start == dt.datetime(2026, 11, 27, 6, 30, tzinfo=dt.timezone.utc)
        assert len(legs.sets) == 9 and legs.sets[-1].end <= legs.end

        run = next(p for p in planned if p.key == "individual-i-1")
        assert run.health_type == "running" and run.distance_m == 5200 and not run.sets
        assert run.start == dt.datetime(2026, 11, 26, 11, 15, tzinfo=dt.timezone.utc)

        for act in planned:
            data = s2g.encode_fit(act, cfg)
            chk = Decoder(Stream.from_byte_array(bytearray(data)))
            assert chk.is_fit() and chk.check_integrity()
            dec = Decoder(Stream.from_byte_array(bytearray(data)))
            msgs, errors = dec.read(convert_datetimes_to_dates=True)
            assert not errors, errors
            sess = msgs["session_mesgs"][0]
            print(act.key, sess["sport"], sess["sub_sport"], sess["total_elapsed_time"],
                  sess.get("total_calories"), sess.get("total_distance"))
            exp_sport, exp_sub = s2g.fit_sport(act.health_type)
            assert sess["sport"] == exp_sport and sess["sub_sport"] == exp_sub
            if act.sets:
                sets = msgs["set_mesgs"]
                active = [x for x in sets if x["set_type"] == "active"]
                assert len(active) == len(act.sets)
                for x in active[:3]:
                    print("   set", x.get("category"), x.get("category_subtype"), x.get("repetitions"), x.get("weight"), x.get("duration"))
                if act.key == "preset-p-1":
                    assert active[0]["category"] in (["bench_press"], "bench_press")
                    assert active[0]["repetitions"] == 10 and abs(active[0]["weight"] - 60) < 0.1
                    assert sess["total_elapsed_time"] == 55 * 60
                    assert active[0]["weight_display_unit"] == "pound"

        # Workouts
        presets = sparky.workout_presets()
        w = s2g.build_workout(presets[0], mapper, cfg)
        from garminconnect.workout import StrengthWorkout
        StrengthWorkout(**w)  # validates the shape against the library model
        steps = w["workoutSegments"][0]["workoutSteps"]
        orders = []
        def walk(ss):
            for st in ss:
                orders.append(st["stepOrder"])
                if st["type"] == "RepeatGroupDTO": walk(st["workoutSteps"])
        walk(steps)
        assert orders == list(range(1, len(orders) + 1)), orders
        kinds = [(st["type"], st.get("numberOfIterations")) for st in steps]
        print("workout steps:", kinds)
        # bench 1x10 (+rest), bench 2x8 repeat, superset repeat x3, plank
        assert kinds[0][0] == "ExecutableStepDTO" and ("RepeatGroupDTO", 2) in kinds and ("RepeatGroupDTO", 3) in kinds
        sup = [st for st in steps if st.get("numberOfIterations") == 3][0]
        assert len(sup["workoutSteps"]) == 3  # lateral raise, pushdown, rest
        assert steps[-1]["endCondition"]["conditionTypeKey"] == "time"  # plank 60s, trailing rest dropped
        # 200 lb stored by Sparky as kg must reach Garmin as 90.718474 kg, not grams.
        lb200 = 200 * 0.45359237
        step = s2g._exercise_step(s2g.GarminExercise("BENCH_PRESS", "BARBELL_BENCH_PRESS"), "Bench", {"reps": 5, "weight": lb200})
        assert step["weightUnit"]["unitKey"] == "kilogram"
        assert abs(step["weightValue"] - 90.718474) < 1e-6
        assert round(step["weightValue"] / 0.45359237, 3) == 200.0
        print("mapping approx:", mapper.approximate, "unmapped:", mapper.unmapped)

        # CLI dry runs
        assert s2g.main(["activities", "--since", "2026-11-01", "--dry-run", "--save-fit", tmp + "/fit"]) == 0
        assert len(list(Path(tmp, "fit").glob("*.fit"))) == 3
        assert s2g.main(["workouts", "--dry-run"]) == 0
    print("ALL OK")

if __name__ == "__main__":
    test_all()
