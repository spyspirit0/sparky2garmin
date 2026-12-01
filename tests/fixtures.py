"""Sample SparkyFitness API responses, shaped like the v2 zod schemas."""

def _snap(name, category="Strength", modality="weight_reps", hat=None):
    return {"id": "00000000-0000-0000-0000-000000000001", "name": name, "category": category,
            "modality": modality, "images": None, "primary_muscles": None, "secondary_muscles": None,
            "equipment": None, "instructions": None, "force": None, "level": None, "mechanic": None,
            "health_activity_type": hat}

def _set(n, reps=None, weight=None, duration=None, rest=90, started=None, completed=None):
    return {"id": n, "set_number": n, "set_type": "working", "reps": reps, "weight": weight,
            "duration": duration, "rest_time": rest, "notes": None, "rpe": None,
            "completed_at": completed, "started_at": started, "is_pr": False}

def _entry(eid, name, sets, **kw):
    base = {"id": eid, "exercise_id": "x", "duration_minutes": kw.pop("duration_minutes", 0),
            "calories_burned": kw.pop("calories_burned", 50), "entry_date": "2026-11-28",
            "entry_time": kw.pop("entry_time", None), "notes": None, "distance": kw.pop("distance", None),
            "avg_heart_rate": kw.pop("avg_heart_rate", None), "source": kw.pop("source", "Manual"),
            "sets": sets, "exercise_snapshot": _snap(name, **kw.pop("snap", {})), "activity_details": [],
            "superset_group": None}
    base.update(kw)
    return base

SESSIONS = [
    {   # completed strength workout, sets timed by the live workout screen
        "type": "preset", "id": "p-1", "entry_date": "2026-11-28", "workout_preset_id": 3,
        "name": "Push Day", "description": None, "notes": "Bonne séance", "source": "sparky",
        "status": "completed", "finished_at": "2026-11-28T18:55:00Z", "total_duration_minutes": 55,
        "activity_details": [],
        "exercises": [
            _entry("e-1", "Barbell Bench Press - Medium Grip", [
                _set(1, 10, 60, started="2026-11-28T18:00:00Z", completed="2026-11-28T18:00:50Z"),
                _set(2, 8, 65, started="2026-11-28T18:02:30Z", completed="2026-11-28T18:03:15Z"),
                _set(3, 8, 65, started="2026-11-28T18:05:00Z", completed="2026-11-28T18:05:45Z"),
            ], calories_burned=120),
            _entry("e-2", "Développé militaire haltères", [
                _set(1, 12, 20, started="2026-11-28T18:10:00Z", completed="2026-11-28T18:10:40Z"),
                _set(2, 12, 20, started="2026-11-28T18:12:00Z", completed="2026-11-28T18:12:40Z"),
            ], calories_burned=80),
            _entry("e-3", "Plank", [
                _set(1, None, None, duration=60, started="2026-11-28T18:20:00Z", completed="2026-11-28T18:21:00Z"),
            ], snap={"modality": "duration"}, calories_burned=10),
        ],
    },
    {   # manual strength session without timestamps
        "type": "preset", "id": "p-2", "entry_date": "2026-11-27", "workout_preset_id": None,
        "name": "Jambes", "description": None, "notes": None, "source": "Manual",
        "status": "completed", "finished_at": None, "total_duration_minutes": 40, "activity_details": [],
        "exercises": [
            _entry("e-4", "Squat", [_set(i, 5, 100) for i in range(1, 6)], entry_time="07:30"),
            _entry("e-5", "Romanian Deadlift", [_set(i, 10, 70) for i in range(1, 4)]),
            _entry("e-6", "Exercice maison bizarre", [_set(1, 15, None)]),
        ],
    },
    {   # manual run
        "type": "individual", "id": "i-1", "name": "Course", "exercise_id": "y", "duration_minutes": 32,
        "calories_burned": 350, "entry_date": "2026-11-26", "entry_time": "12:15:00", "record_timezone": None,
        "notes": "Footing tranquille", "distance": 5.2, "avg_heart_rate": 148, "max_heart_rate": 171,
        "source": "Manual", "sets": [], "exercise_snapshot": _snap("Running", "Cardio", "duration_distance"),
        "activity_details": [], "superset_group": None,
    },
    {   # imported from Garmin: must be skipped
        "type": "individual", "id": "i-2", "name": "Strength", "exercise_id": "z", "duration_minutes": 50,
        "calories_burned": 300, "entry_date": "2026-11-25", "entry_time": "18:00", "notes": None,
        "distance": None, "avg_heart_rate": 120, "source": "garmin", "sets": [],
        "exercise_snapshot": _snap("Strength"), "activity_details": [], "superset_group": None,
    },
    {   # planned only: must be skipped
        "type": "preset", "id": "p-3", "entry_date": "2026-11-29", "workout_preset_id": 3, "name": "Pull",
        "description": None, "notes": None, "source": "Workout Plan", "status": "planned", "finished_at": None,
        "total_duration_minutes": 0, "activity_details": [], "exercises": [_entry("e-7", "Pull Up", [_set(1, 8)])],
    },
]

PRESETS = [
    {"id": 3, "user_id": "u-1", "name": "Push Day", "description": "Pecs / épaules", "is_public": False,
     "workout_format": "standard", "exercises": [
        {"id": 1, "exercise_id": "a", "image_url": None, "exercise_name": "Barbell Bench Press - Medium Grip",
         "category": "Strength", "superset_group": None,
         "sets": [_set(1, 10, 60, rest=120), _set(2, 8, 65, rest=120), _set(3, 8, 65, rest=120)]},
        {"id": 2, "exercise_id": "b", "image_url": None, "exercise_name": "Dumbbell Lateral Raise",
         "category": "Strength", "superset_group": 1, "sets": [_set(i, 15, 8, rest=60) for i in (1, 2, 3)]},
        {"id": 3, "exercise_id": "c", "image_url": None, "exercise_name": "Triceps Pushdown",
         "category": "Strength", "superset_group": 1, "sets": [_set(i, 12, 25, rest=60) for i in (1, 2, 3)]},
        {"id": 4, "exercise_id": "d", "image_url": None, "exercise_name": "Plank",
         "category": "Strength", "superset_group": None, "sets": [_set(1, None, None, duration=60, rest=0)]},
     ]},
    {"id": 9, "user_id": "someone-else", "name": "Public preset", "description": None, "is_public": True,
     "workout_format": "standard", "exercises": [
        {"id": 5, "exercise_id": "e", "image_url": None, "exercise_name": "Squat", "category": "Strength",
         "superset_group": None, "sets": [_set(1, 5, 100)]}]},
]

def _assign(aid, dow, preset_id=None, preset_name=None, exercise=None, sets=None, session_index=0, name=None):
    return {"id": aid, "day_of_week": dow, "sort_order": aid, "session_index": session_index,
            "session_name": name, "workout_preset_id": preset_id, "workout_preset_name": preset_name,
            "exercise_id": "ex" if exercise else None, "exercise_name": exercise, "sets": sets or []}

PLANS = [
    {"id": 1, "user_id": "u-1", "plan_name": "Split 3 jours", "description": None, "start_date": "2026-11-01",
     "end_date": None, "is_active": True, "schedule_type": "weekly", "entry_mode": "prompt",
     "assignments": [
        _assign(1, 1, preset_id=3, preset_name="Push Day"),            # Monday
        _assign(2, 3, preset_id=9, preset_name="Public preset"),       # Wednesday (not synced yet)
        _assign(3, 5, exercise="Squat", sets=[_set(1, 5, 100), _set(2, 5, 100)], name="Jambes"),  # Friday
        _assign(4, 5, exercise="Leg Press", sets=[_set(1, 10, 150)], name="Jambes"),
     ]},
    {"id": 2, "user_id": "u-1", "plan_name": "Cycle A/B", "description": None, "start_date": "2026-11-01",
     "end_date": None, "is_active": True, "schedule_type": "sequential", "entry_mode": "prompt",
     "assignments": [_assign(5, None, preset_id=3, preset_name="Push Day", session_index=0)]},
    {"id": 3, "user_id": "u-1", "plan_name": "Ancien", "description": None, "start_date": "2026-01-01",
     "end_date": "2026-02-01", "is_active": False, "schedule_type": "weekly", "entry_mode": "prompt",
     "assignments": [_assign(6, 2, preset_id=3, preset_name="Push Day")]},
]

CHECK_INS = [  # newest first, like the API
    {"id": "c3", "entry_date": "2026-11-29", "updated_at": "2026-11-29T12:05:00Z", "weight": 90.718474,
     "body_fat_percentage": 18.4, "body_water_percentage": 55.1, "muscle_mass_kg": 70.2, "bone_mass_kg": 3.4,
     "bmr": 1850, "height": 180, "neck": 40, "waist": 88, "hips": None, "steps": None},
    {"id": "c2", "entry_date": "2026-11-28", "updated_at": "2026-11-28T06:30:00Z", "weight": 91.2,
     "body_fat_percentage": None, "height": None},
    {"id": "c1", "entry_date": "2026-11-27", "updated_at": "2026-11-27T07:00:00Z", "weight": None, "waist": 89},
]
