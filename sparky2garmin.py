#!/usr/bin/env python3
"""sparky2garmin: copy SparkyFitness exercises and workouts to Garmin Connect.

Two things are synced:

* Completed exercise sessions from the SparkyFitness diary become Garmin
  Connect activities. Each session is encoded as a FIT activity file (strength
  sessions carry every set: exercise, reps, weight, rest) and uploaded.
* Workout presets (the reusable workouts) become Garmin Connect workouts that
  can be sent to a watch.

Only data created in SparkyFitness itself is sent (sources Manual, Sparky,
Workout Preset, Workout Plan), the same rule SparkyFitness uses for its own
Apple Health / Health Connect write-back. Anything imported from Garmin,
Strava, a health store, etc. is never sent back, so no duplicate loops.

A local state file remembers what was already sent, so the tool can run
repeatedly (cron) without creating duplicates.
"""

from __future__ import annotations

import argparse
import datetime as dt
import difflib
import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("sparky2garmin")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

USER_ORIGINATED_SOURCES = {"manual", "sparky", "workout preset", "workout plan"}


def load_env_file(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines); real env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


def env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on", "oui"}


def env_int(name: str, default: int) -> int:
    value = os.getenv(name)
    return int(value) if value not in (None, "") else default


@dataclass
class Config:
    sparky_url: str
    sparky_api_key: str
    sparky_verify_ssl: bool
    garmin_email: str | None
    garmin_password: str | None
    garmin_tokenstore: str
    garmin_is_cn: bool
    data_dir: Path
    timezone: str | None
    lookback_days: int
    schedule_days: int
    default_set_seconds: int
    default_rest_seconds: int
    workout_name_prefix: str
    activity_name_prefix: str
    extra_sources: set[str]
    use_import_endpoint: bool
    fit_manufacturer: str
    fit_product: int | None
    weight_unit: str  # "auto", "kg" or "lb"

    @property
    def state_path(self) -> Path:
        return self.data_dir / "state.json"

    @property
    def exercise_map_path(self) -> Path:
        return self.data_dir / "exercise_map.json"

    @classmethod
    def from_env(cls) -> Config:
        data_dir = Path(os.getenv("DATA_DIR", Path(__file__).resolve().parent / "data"))
        url = os.getenv("SPARKY_URL", "").rstrip("/")
        product = os.getenv("FIT_PRODUCT", "")
        return cls(
            sparky_url=url,
            sparky_api_key=os.getenv("SPARKY_API_KEY", ""),
            sparky_verify_ssl=env_bool("SPARKY_VERIFY_SSL", True),
            garmin_email=os.getenv("GARMIN_EMAIL") or None,
            garmin_password=os.getenv("GARMIN_PASSWORD") or None,
            garmin_tokenstore=str(
                Path(os.getenv("GARMIN_TOKENSTORE", str(data_dir / "garmin_tokens"))).expanduser()
            ),
            garmin_is_cn=env_bool("GARMIN_IS_CN", False),
            data_dir=data_dir,
            timezone=os.getenv("TIMEZONE") or None,
            lookback_days=env_int("LOOKBACK_DAYS", 14),
            schedule_days=env_int("SCHEDULE_DAYS", 28),
            default_set_seconds=env_int("DEFAULT_SET_SECONDS", 45),
            default_rest_seconds=env_int("DEFAULT_REST_SECONDS", 90),
            workout_name_prefix=os.getenv("WORKOUT_NAME_PREFIX", ""),
            activity_name_prefix=os.getenv("ACTIVITY_NAME_PREFIX", ""),
            extra_sources={
                s.strip().lower()
                for s in os.getenv("EXTRA_SOURCES", "").split(",")
                if s.strip()
            },
            use_import_endpoint=env_bool("GARMIN_USE_IMPORT_ENDPOINT", False),
            fit_manufacturer=os.getenv("FIT_MANUFACTURER", "development"),
            fit_product=int(product) if product else None,
            weight_unit=(os.getenv("WEIGHT_UNIT") or "auto").strip().lower(),
        )


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"activities": {}, "workouts": {}, "schedule": {}, "plan_workouts": {}}
        if path.is_file():
            self.data.update(json.loads(path.read_text(encoding="utf-8")))

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    @property
    def activities(self) -> dict[str, Any]:
        return self.data["activities"]

    @property
    def workouts(self) -> dict[str, Any]:
        return self.data["workouts"]

    @property
    def schedule(self) -> dict[str, Any]:
        return self.data.setdefault("schedule", {})

    @property
    def plan_workouts(self) -> dict[str, Any]:
        return self.data.setdefault("plan_workouts", {})

    @property
    def weights(self) -> dict[str, Any]:
        return self.data.setdefault("weights", {})


def content_hash(obj: Any) -> str:
    return hashlib.sha1(
        json.dumps(obj, sort_keys=True, ensure_ascii=False, default=str).encode()
    ).hexdigest()


# ---------------------------------------------------------------------------
# SparkyFitness API client
# ---------------------------------------------------------------------------


class SparkyClient:
    """Read-only client. A read-only API key is enough."""

    def __init__(self, cfg: Config):
        if not cfg.sparky_url or not cfg.sparky_api_key:
            raise SystemExit("SPARKY_URL et SPARKY_API_KEY doivent être définis (voir .env).")
        self.base = cfg.sparky_url
        self.session = requests.Session()
        self.session.headers.update(
            {"Authorization": f"Bearer {cfg.sparky_api_key}", "Accept": "application/json"}
        )
        self.session.verify = cfg.sparky_verify_ssl

    def get(self, path: str, **params: Any) -> Any:
        url = f"{self.base}/api/{path.lstrip('/')}"
        resp = self.session.get(url, params=params or None, timeout=60)
        if resp.status_code == 401:
            raise SystemExit("SparkyFitness: clé API refusée (401).")
        resp.raise_for_status()
        return resp.json()

    def whoami(self) -> dict[str, Any]:
        return self.get("identity/user")

    def preferences(self) -> dict[str, Any]:
        if not hasattr(self, "_prefs"):
            try:
                self._prefs = self.get("user-preferences") or {}
            except requests.RequestException:
                self._prefs = {}
        return self._prefs

    def timezone(self) -> str | None:
        return self.preferences().get("timezone") or None

    def weight_unit(self) -> str | None:
        unit = (self.preferences().get("default_weight_unit") or "").strip().lower()
        return "lb" if unit in {"lb", "lbs", "pound", "pounds"} else ("kg" if unit else None)

    def sessions_since(self, since: dt.date) -> list[dict[str, Any]]:
        """Diary sessions (newest first) with entry_date >= since."""
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get("v2/exercise-entries/history", page=page, pageSize=100)
            sessions = data.get("sessions", [])
            stop = False
            for s in sessions:
                d = (s.get("entry_date") or "")[:10]
                if d and d < since.isoformat():
                    stop = True
                    continue
                out.append(s)
            pagination = data.get("pagination") or {}
            has_more = pagination.get("hasMore")
            if has_more is None:
                total_pages = pagination.get("totalPages") or pagination.get("total_pages")
                has_more = bool(total_pages and page < total_pages) or (
                    total_pages is None and len(sessions) == 100
                )
            if stop or not sessions or not has_more:
                break
            page += 1
        return out

    def check_ins(self, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
        data = self.get(f"measurements/check-in-measurements-range/{start.isoformat()}/{end.isoformat()}")
        return data if isinstance(data, list) else []

    def workout_plans(self) -> list[dict[str, Any]]:
        data = self.get("workout-plan-templates")
        return data if isinstance(data, list) else (data or {}).get("plans", [])

    def workout_preset(self, preset_id: int | str) -> dict[str, Any]:
        return self.get(f"workout-presets/{preset_id}")

    def workout_presets(self) -> list[dict[str, Any]]:
        presets: list[dict[str, Any]] = []
        page = 1
        while True:
            data = self.get("workout-presets", page=page, limit=50)
            batch = data.get("presets", []) if isinstance(data, dict) else data
            presets.extend(batch)
            total = data.get("total", len(presets)) if isinstance(data, dict) else len(presets)
            if not batch or len(presets) >= total:
                break
            page += 1
        return presets


# ---------------------------------------------------------------------------
# Exercise mapping: Sparky exercise name -> Garmin category / exercise
# ---------------------------------------------------------------------------

_SYNONYMS = {
    "db": "dumbbell", "dbs": "dumbbell", "bb": "barbell", "kb": "kettlebell",
    "pullup": "pull up", "pullups": "pull up", "chinup": "chin up", "chinups": "chin up",
    "pushup": "push up", "pushups": "push up", "situp": "sit up", "situps": "sit up",
    "flye": "fly", "flyes": "fly", "flys": "fly", "ohp": "overhead press",
    "rdl": "romanian deadlift", "skullcrusher": "skull crusher", "skullcrushers": "skull crusher",
    "lat": "lat", "pulldown": "pull down", "pulldowns": "pull down",
}
_STOPWORDS = {"with", "the", "a", "an", "on", "of", "and", "to", "on", "in", "de", "du", "la", "le", "les", "au", "a", "avec"}

# Keyword fallback when no catalog name is close: (regex on normalized name, category).
# French keywords included. First match wins, so specific rules come first.
_CATEGORY_RULES: list[tuple[str, str]] = [
    (r"\bleg curl|\bhamstring curl|\bischio", "LEG_CURL"),
    (r"\bleg raise|\bknee raise|\breleve jambe", "LEG_RAISE"),
    (r"\blateral raise|\bside raise|\belevation laterale|\bfront raise|\belevation frontale", "LATERAL_RAISE"),
    (r"\bcalf|\bmollet", "CALF_RAISE"),
    (r"\bbench press|\bdeveloppe couche|\bchest press|\bdeveloppe incline|\bdeveloppe decline|\b(incline|decline|floor)\b.*\bpress", "BENCH_PRESS"),
    (r"\bdeadlift|\bsouleve terre|\bgood morning", "DEADLIFT"),
    (r"\bhip thrust|\bglute bridge|\bpont fessier|\bhip raise", "HIP_RAISE"),
    (r"\bkettlebell swing|\bswing", "HIP_SWING"),
    (r"\bclean|\bsnatch|\bjerk|\barrache|\bepaule jete", "OLYMPIC_LIFT"),
    (r"\bsquat|\bleg press|\bpresse cuisse|\bhack", "SQUAT"),
    (r"\blunge|\bfente|\bsplit squat|\bstep up", "LUNGE"),
    (r"\bpull up|\bchin up|\btraction|\bpull down|\btirage vertical|\blat pull", "PULL_UP"),
    (r"\bpush up|\bpompe", "PUSH_UP"),
    (r"\bdip|\btricep|\bskull crusher|\bextension triceps|\bkickback", "TRICEPS_EXTENSION"),
    (r"\bcurl", "CURL"),
    (r"\brow|\browing|\btirage horizontal|\btirage", "ROW"),
    (r"\bshoulder press|\boverhead press|\bmilitary press|\bdeveloppe militaire|\bdeveloppe epaule|\barnold", "SHOULDER_PRESS"),
    (r"\bfly|\bpec deck|\becarte|\bcrossover", "FLYE"),
    (r"\bshrug|\bhaussement", "SHRUG"),
    (r"\bplank|\bgainage", "PLANK"),
    (r"\bcrunch|\babdo", "CRUNCH"),
    (r"\bsit up", "SIT_UP"),
    (r"\bhyperextension|\bback extension|\blombaire", "HYPEREXTENSION"),
    (r"\bcarry|\bfarmer", "CARRY"),
    (r"\bwood ?chop|\bchop", "CHOP"),
    (r"\bburpee|\bjumping jack|\bmountain climber", "TOTAL_BODY"),
    (r"\bbox jump|\bjump|\bsaut|\bplyo", "PLYO"),
    (r"\bbattle rope", "BATTLE_ROPE"),
    (r"\bsled|\btraineau", "SLED"),
    (r"\bsandbag", "SANDBAG"),
    (r"\bstretch|\betirement|\bwarm ?up|\bechauffement|\bmobilit", "WARM_UP"),
    (r"\bpress|\bdeveloppe", "SHOULDER_PRESS"),
]


def normalize_name(name: str) -> list[str]:
    text = unicodedata.normalize("NFKD", name or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    tokens: list[str] = []
    for tok in text.split():
        tok = _SYNONYMS.get(tok, tok)
        for t in tok.split():
            if t in _STOPWORDS:
                continue
            if len(t) > 4 and t.endswith("ches"):
                t = t[:-2]
            elif len(t) > 3 and t.endswith("s") and not t.endswith("ss"):
                t = t[:-1]
            tokens.append(t)
    return tokens


# Common gym / machine names (free-exercise-db naming used by SparkyFitness)
# whose closest Garmin catalog entry the automatic matching misses.
# Keys are lowercase; values are exact Garmin catalog names or
# {"category": ..., "exercise": ...}. A user's exercise_map.json wins over these.
BUILTIN_MAP: dict[str, Any] = {
    "ab crunch machine": "Crunch",
    "alternate hammer curl": "Dumbbell Hammer Curl",
    "hammer curls": "Dumbbell Hammer Curl",
    "barbell curl": "Barbell Biceps Curl",
    "ez-bar curl": "Close-grip EZ-Bar Biceps Curl",
    "reverse barbell curl": "Reverse-grip Barbell Biceps Curl",
    "standing biceps cable curl": "Cable Biceps Curl",
    "preacher curl": "EZ-Bar Preacher Curl",
    "machine preacher curls": "EZ-Bar Preacher Curl",
    "seated dumbbell palms-down wrist curl": "Dumbbell Reverse Wrist Curl",
    "seated dumbbell palms-up wrist curl": "Dumbbell Wrist Curl",
    "palms-down wrist curl over a bench": "Barbell Reverse Wrist Curl",
    "palms-up barbell wrist curl over a bench": "Barbell Wrist Curl",
    "calf press": "Seated Calf Raise",
    "calf press on the leg press machine": "Calf Raise",
    "seated calf raise": "Seated Calf Raise",
    "leverage incline chest press": "Incline Smith Machine Bench Press",
    "leverage chest press": "Smith Machine Bench Press",
    "machine bench press": "Smith Machine Bench Press",
    "smith machine incline bench press": "Incline Smith Machine Bench Press",
    "machine shoulder (military) press": "Military Press",
    "leverage shoulder press": "Military Press",
    "machine triceps extension": "Triceps Extension",
    "triceps pushdown": "Triceps Extension",
    "triceps pushdown - rope attachment": "Triceps Extension",
    "seated leg curl": "Leg Curl",
    "lying leg curls": "Leg Curl",
    "leg extensions": {"category": "SQUAT", "exercise": ""},
    "butterfly": "Fly",
    "pec deck": "Fly",
    "cable crossover": "Cable Crossover",
    "thigh abductor": "Standing Hip Abduction",
    "thigh adductor": "Standing Adduction",
    "lat pulldown": "Lat Pull-down",
    "wide-grip lat pulldown": "Wide-grip Lat Pull-down",
    "seated cable rows": "Seated Cable Row",
    "leg press": "Leg Press",
    "smith machine squat": "Squat",
    "hack squat": "Squat",
}


@dataclass
class GarminExercise:
    category: str | None  # e.g. "BENCH_PRESS"; None = unknown
    exercise: str = ""  # e.g. "BARBELL_BENCH_PRESS"; "" = category only
    display: str = ""
    how: str = ""  # override / exact / fuzzy / keyword / unknown


class ExerciseMapper:
    def __init__(self, overrides_path: Path):
        from garminconnect.exercises import EXERCISES

        self.catalog = EXERCISES
        self.by_lower = {e["name"].lower(): e for e in EXERCISES}
        self.index = [(e, set(normalize_name(e["name"])), " ".join(sorted(normalize_name(e["name"])))) for e in EXERCISES]
        self.overrides: dict[str, Any] = {}
        self.overrides_path = overrides_path
        if overrides_path.is_file():
            raw = json.loads(overrides_path.read_text(encoding="utf-8"))
            self.overrides = {k.strip().lower(): v for k, v in raw.items() if not k.startswith("_")}
        self.cache: dict[str, GarminExercise] = {}
        self.unmapped: set[str] = set()
        self.approximate: dict[str, str] = {}

    def _from_override(self, value: Any) -> GarminExercise | None:
        if isinstance(value, str):
            entry = self.by_lower.get(value.strip().lower())
            if entry:
                return GarminExercise(entry["category"], entry["exercise"], entry["name"], "override")
            if value.strip().upper() in {e["category"] for e in self.catalog}:
                return GarminExercise(value.strip().upper(), "", value, "override")
            log.warning("exercise_map.json: '%s' n'existe pas dans le catalogue Garmin", value)
            return None
        if isinstance(value, dict) and value.get("category"):
            return GarminExercise(value["category"].upper(), (value.get("exercise") or "").upper(), value.get("category"), "override")
        return None

    def resolve(self, name: str) -> GarminExercise:
        key = (name or "").strip().lower()
        if key in self.cache:
            return self.cache[key]
        result = self._resolve(name)
        self.cache[key] = result
        if result.how == "unknown":
            self.unmapped.add(name)
        elif result.how in {"fuzzy", "keyword"}:
            self.approximate[name] = f"{result.display} ({result.how})"
        return result

    def _resolve(self, name: str) -> GarminExercise:
        key = (name or "").strip().lower()
        if key in self.overrides:
            hit = self._from_override(self.overrides[key])
            if hit:
                return hit
        if key in BUILTIN_MAP:
            hit = self._from_override(BUILTIN_MAP[key])
            if hit:
                hit.how = "builtin"
                return hit
        if key in self.by_lower:
            e = self.by_lower[key]
            return GarminExercise(e["category"], e["exercise"], e["name"], "exact")
        tokens = normalize_name(name)
        if not tokens:
            return GarminExercise(None, "", name, "unknown")
        a = set(tokens)
        a_sorted = " ".join(sorted(tokens))
        best, best_score = None, 0.0
        for e, b, b_sorted in self.index:
            if not b:
                continue
            inter = len(a & b)
            if inter == 0:
                continue
            cont_b = inter / len(b)  # Garmin name covered by the Sparky name
            cont_a = inter / len(a)  # Sparky name covered by the Garmin name
            jaccard = inter / len(a | b)
            seq = difflib.SequenceMatcher(None, a_sorted, b_sorted).ratio()
            score = max(
                0.5 * cont_b + 0.3 * jaccard + 0.2 * seq,
                0.35 * cont_b + 0.25 * cont_a + 0.25 * jaccard + 0.15 * seq,
            )
            if score > best_score:
                best, best_score = e, score
        if best and best_score >= 0.78:
            how = "exact" if best_score >= 0.999 else "fuzzy"
            return GarminExercise(best["category"], best["exercise"], best["name"], how)
        text = " ".join(tokens)
        for pattern, category in _CATEGORY_RULES:
            if re.search(pattern, text):
                return GarminExercise(category, "", category.replace("_", " ").title(), "keyword")
        return GarminExercise(None, "", name, "unknown")


# ---------------------------------------------------------------------------
# Activity type: Sparky exercise -> FIT sport / sub_sport (port of Sparky's
# resolveHealthActivityType, reduced to what Garmin distinguishes)
# ---------------------------------------------------------------------------

STRENGTH_MODALITIES = {"weight_reps", "reps_only", "bodyweight_reps", "weight_duration", "weight_distance"}
_INDOOR = re.compile(r"\b(indoor|treadmill|tapis|stationary|spin|machine|ergometer|erg|peloton|trainer|turbo|home ?trainer|velo d.appartement)")

# HealthActivityType key (Sparky) -> (FIT sport, FIT sub_sport)
HEALTH_TO_FIT: dict[str, tuple[str, str]] = {
    "strength_training": ("training", "strength_training"),
    "functional_strength_training": ("training", "strength_training"),
    "weightlifting": ("training", "strength_training"),
    "core_training": ("training", "strength_training"),
    "calisthenics": ("training", "strength_training"),
    "running": ("running", "generic"),
    "running_treadmill": ("running", "treadmill"),
    "walking": ("walking", "generic"),
    "walking_treadmill": ("walking", "indoor_walking"),
    "hiking": ("hiking", "generic"),
    "cycling": ("cycling", "generic"),
    "cycling_indoor": ("cycling", "indoor_cycling"),
    "rowing": ("rowing", "generic"),
    "rowing_machine": ("rowing", "indoor_rowing"),
    "swimming_pool": ("swimming", "lap_swimming"),
    "swimming_open_water": ("swimming", "open_water"),
    "elliptical": ("fitness_equipment", "elliptical"),
    "stair_climbing_machine": ("fitness_equipment", "stair_climbing"),
    "stairs": ("floor_climbing", "generic"),
    "hiit": ("hiit", "generic"),
    "cross_training": ("hiit", "generic"),
    "boot_camp": ("hiit", "generic"),
    "jump_rope": ("jump_rope", "generic"),
    "yoga": ("training", "yoga"),
    "pilates": ("training", "pilates"),
    "barre": ("training", "pilates"),
    "stretching": ("training", "flexibility_training"),
    "cooldown": ("training", "flexibility_training"),
    "preparation_and_recovery": ("training", "flexibility_training"),
    "breathing": ("training", "breathing"),
    "mixed_cardio": ("training", "cardio_training"),
    "cardio_dance": ("dance", "generic"),
    "social_dance": ("dance", "generic"),
    "boxing": ("boxing", "generic"),
    "kickboxing": ("boxing", "generic"),
    "martial_arts": ("mixed_martial_arts", "generic"),
    "climbing": ("rock_climbing", "generic"),
    "tennis": ("tennis", "generic"),
    "soccer": ("soccer", "generic"),
    "basketball": ("basketball", "generic"),
    "volleyball": ("volleyball", "generic"),
    "golf": ("golf", "generic"),
    "paddle_sports": ("paddling", "generic"),
    "cross_country_skiing": ("cross_country_skiing", "generic"),
    "downhill_skiing": ("alpine_skiing", "generic"),
    "snowboarding": ("snowboarding", "generic"),
    "snowshoeing": ("snowshoeing", "generic"),
    "skating": ("inline_skating", "generic"),
    "ice_skating": ("ice_skating", "generic"),
    "surfing": ("surfing", "generic"),
    "sailing": ("sailing", "generic"),
}

_NAME_RULES: list[tuple[str, Any]] = [
    (r"\b(walk|marche|stroll)", lambda n: "walking_treadmill" if _INDOOR.search(n) else "walking"),
    (r"\b(hik|trek|randonn)", "hiking"),
    (r"\b(run|jog|sprint|course a pied|footing)", lambda n: "running_treadmill" if _INDOOR.search(n) else "running"),
    (r"\b(cycl|bik|bicycl|ride|riding|spin|velo)", lambda n: "cycling_indoor" if _INDOOR.search(n) else "cycling"),
    (r"\b(rowing|row machine|rameur|ergometer)", lambda n: "rowing_machine" if (_INDOOR.search(n) or "rameur" in n) else "rowing"),
    (r"\b(swim|natation|nage)", lambda n: "swimming_open_water" if re.search(r"\b(open water|ocean|lake|sea|river|lac|mer|eau libre)", n) else "swimming_pool"),
    (r"\belliptic", "elliptical"),
    (r"\b(stair ?master|stepmill|stepper)", "stair_climbing_machine"),
    (r"\b(stair|escalier)", "stairs"),
    (r"\b(hiit|tabata|interval|fractionn)", "hiit"),
    (r"\bkick ?box", "kickboxing"),
    (r"\bbox(ing|e)?\b", "boxing"),
    (r"\b(martial|karate|judo|taekwondo|jiu|bjj|muay|krav)", "martial_arts"),
    (r"\byoga", "yoga"),
    (r"\bpilates", "pilates"),
    (r"\bbarre", "barre"),
    (r"\b(zumba|danc|danse)", "cardio_dance"),
    (r"\b(stretch|etirement|mobilit|flexib|souplesse)", "stretching"),
    (r"\b(cool ?down|retour au calme)", "cooldown"),
    (r"\b(foam roll|recovery|recuperation|warm ?up|echauffement)", "preparation_and_recovery"),
    (r"\b(breath|meditat|respiration)", "breathing"),
    (r"\b(jump ?rope|skipping|corde a sauter)", "jump_rope"),
    (r"\b(crossfit|cross training|wod)", "cross_training"),
    (r"\bboot ?camp", "boot_camp"),
    (r"\b(climb|boulder|escalade)", "climbing"),
    (r"\b(cross ?country ski|nordic ski|ski de fond)", "cross_country_skiing"),
    (r"\bsnowboard", "snowboarding"),
    (r"\b(snowshoe|raquette)", "snowshoeing"),
    (r"\bski", "downhill_skiing"),
    (r"\b(paddl|kayak|canoe|sup\b)", "paddle_sports"),
    (r"\btennis", "tennis"),
    (r"\b(soccer|football|futsal)", "soccer"),
    (r"\bbasket", "basketball"),
    (r"\bvolley", "volleyball"),
    (r"\bgolf", "golf"),
    (r"\b(weightlift|olympic lift|halterophil)", "weightlifting"),
    (r"\b(strength|weight|lifting|resistance|musculation|renforcement)", "strength_training"),
]


def _plain(text: str) -> str:
    text = unicodedata.normalize("NFKD", text or "")
    return "".join(c for c in text if not unicodedata.combining(c)).lower().strip()


def health_activity_type(entry: dict[str, Any], name: str) -> str:
    snap = entry.get("exercise_snapshot") or {}
    override = snap.get("health_activity_type")
    if override:
        return override
    modality = snap.get("modality")
    category = _plain(snap.get("category") or entry.get("category") or "")
    if (modality and modality in STRENGTH_MODALITIES) or category == "strength":
        return "strength_training"
    n = _plain(name)
    for pattern, pick in _NAME_RULES:
        if re.search(pattern, n):
            return pick(n) if callable(pick) else pick
    if category == "cardio":
        return "mixed_cardio"
    if category in {"stretching", "flexibility"}:
        return "stretching"
    # Entries with weighted / repped sets are lifts even without metadata.
    if any((s.get("reps") or s.get("weight")) for s in entry.get("sets") or []):
        return "strength_training"
    return "other"


STRENGTH_TYPES = {"strength_training", "functional_strength_training", "weightlifting", "core_training", "calisthenics"}


def session_activity_type(types: list[str]) -> str:
    distinct = list(dict.fromkeys(types))
    if len(distinct) == 1:
        return distinct[0]
    if any(t in STRENGTH_TYPES for t in distinct):
        return "strength_training"
    return "other" if not distinct else "mixed_cardio"


def fit_sport(health_type: str) -> tuple[str, str]:
    return HEALTH_TO_FIT.get(health_type, ("training", "generic"))


# ---------------------------------------------------------------------------
# Planning: which diary sessions become Garmin activities, and with what
# ---------------------------------------------------------------------------


@dataclass
class PlannedSet:
    exercise_name: str
    garmin: GarminExercise
    reps: int | None
    weight_kg: float | None
    start: dt.datetime
    end: dt.datetime
    rest_after: float  # seconds of rest that follows (0 for the last set)


@dataclass
class PlannedActivity:
    key: str
    kind: str
    title: str
    health_type: str
    start: dt.datetime  # aware UTC
    end: dt.datetime
    calories: int | None
    distance_m: float | None
    avg_hr: int | None
    max_hr: int | None
    description: str
    sets: list[PlannedSet] = field(default_factory=list)
    fingerprint: str = ""

    @property
    def is_strength(self) -> bool:
        return self.health_type in STRENGTH_TYPES


def _finite(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and v == v else None


def _parse_instant(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _local_to_utc(date_str: str, time_str: str, tz: str) -> dt.datetime:
    hh, mm, *rest = (time_str or "12:00").split(":")
    ss = int(float(rest[0])) if rest else 0
    d = dt.date.fromisoformat(date_str[:10])
    local = dt.datetime(d.year, d.month, d.day, int(hh), int(mm), ss, tzinfo=ZoneInfo(tz))
    return local.astimezone(dt.timezone.utc)


def _entry_name(entry: dict[str, Any], fallback: str | None = None) -> str:
    return ((entry.get("exercise_snapshot") or {}).get("name") or fallback or "Exercise").strip()


def _calories(entry: dict[str, Any]) -> float | None:
    v = _finite(entry.get("calories_applied"))
    if v is None:
        v = _finite(entry.get("calories_burned"))
    return v if v and v > 0 else None


def _fmt_weight(kg: float) -> str:
    return f"{kg:g} kg"


def exercise_summary(name: str, entry: dict[str, Any]) -> str | None:
    groups: list[list[Any]] = []
    for s in entry.get("sets") or []:
        reps, weight, dur = s.get("reps"), s.get("weight"), s.get("duration")
        if reps is None and weight is None and not dur:
            continue
        sig = (reps, weight, dur)
        if groups and groups[-1][0] == sig:
            groups[-1][1] += 1
        else:
            groups.append([sig, 1])
    if not groups:
        return None
    parts = []
    for (reps, weight, dur), count in groups:
        if reps is not None:
            part = f"{count}×{reps:g}"
        elif dur:
            part = f"{count}×{int(dur)}s"
        else:
            part = f"{count}×"
        if weight:
            part += f" @ {_fmt_weight(weight)}"
        parts.append(part)
    return f"{name} {', '.join(parts)}"


class Planner:
    def __init__(self, cfg: Config, tz: str, mapper: ExerciseMapper, now: dt.datetime | None = None):
        self.cfg = cfg
        self.tz = tz
        self.mapper = mapper
        self.now = now or dt.datetime.now(dt.timezone.utc)
        self.allowed_sources = USER_ORIGINATED_SOURCES | cfg.extra_sources

    def made_in_sparky(self, source: str | None) -> bool:
        s = (source or "").strip().lower()
        return not s or s in self.allowed_sources

    def noon_window(self, date: str, duration_s: float) -> tuple[dt.datetime, dt.datetime]:
        start = _local_to_utc(date, "12:00", self.tz)
        if start + dt.timedelta(seconds=duration_s) > self.now:
            start = self.now - dt.timedelta(seconds=duration_s)
        return start, start + dt.timedelta(seconds=duration_s)

    def plan(self, sessions: list[dict[str, Any]]) -> tuple[list[PlannedActivity], list[str]]:
        planned, skipped = [], []
        for s in sessions:
            label = f"{s.get('entry_date', '')[:10]} {s.get('name') or _entry_name(s)}"
            if not self.made_in_sparky(s.get("source")):
                skipped.append(f"{label}: source '{s.get('source')}' (déjà issue d'un appareil/service)")
                continue
            try:
                act = self._plan_preset(s) if s.get("type") == "preset" else self._plan_individual(s)
            except Exception as exc:  # keep going on one bad session
                skipped.append(f"{label}: erreur de préparation ({exc})")
                continue
            if isinstance(act, str):
                skipped.append(f"{label}: {act}")
            elif act.end > self.now:
                skipped.append(f"{label}: se termine dans le futur")
            else:
                planned.append(act)
        return planned, skipped

    # -- individual ---------------------------------------------------------

    def _plan_individual(self, s: dict[str, Any]) -> PlannedActivity | str:
        if s.get("calorie_link_id"):
            return "liée à une séance de montre (calorie link)"
        duration_s = max(0.0, _finite(s.get("duration_minutes")) or 0.0) * 60
        if duration_s <= 0:
            return "durée nulle"
        date = (s.get("entry_date") or "")[:10]
        if s.get("entry_time"):
            zone = s.get("record_timezone") or self.tz
            try:
                start = _local_to_utc(date, s["entry_time"], zone)
            except Exception:
                start = _local_to_utc(date, s["entry_time"], self.tz)
            end = start + dt.timedelta(seconds=duration_s)
        else:
            start, end = self.noon_window(date, duration_s)
        name = _entry_name(s, s.get("name"))
        htype = health_activity_type(s, name)
        dist_km = _finite(s.get("distance"))
        notes = (s.get("notes") or "").strip()
        summary = exercise_summary(name, s) or ""
        act = PlannedActivity(
            key=f"individual-{s['id']}",
            kind="individual",
            title=name,
            health_type=htype,
            start=start,
            end=end,
            calories=round(_calories(s)) if _calories(s) else None,
            distance_m=dist_km * 1000 if dist_km and dist_km > 0 else None,
            avg_hr=int(s["avg_heart_rate"]) if _finite(s.get("avg_heart_rate")) else None,
            max_hr=int(s["max_heart_rate"]) if _finite(s.get("max_heart_rate")) else None,
            description="\n".join(x for x in (summary, notes) if x),
        )
        if act.is_strength:
            act.sets = self._build_sets([s], [name], start, end)
        act.fingerprint = content_hash(self._fingerprint_source(s))
        return act

    # -- preset (grouped workout) --------------------------------------------

    def _plan_preset(self, s: dict[str, Any]) -> PlannedActivity | str:
        if s.get("status") != "completed" and not s.get("finished_at"):
            return f"séance non terminée (statut {s.get('status')})"
        exercises = s.get("exercises") or []
        if not exercises:
            return "séance sans exercice"
        if any(e.get("calorie_link_id") for e in exercises):
            return "liée à une séance de montre (calorie link)"
        names = [_entry_name(e) for e in exercises]
        date = (s.get("entry_date") or "")[:10]
        duration_s = max(0.0, _finite(s.get("total_duration_minutes")) or 0.0) * 60

        real = [x for e in exercises for x in self._real_set_times(e)]
        start = end = None
        if real:
            start = min(a for a, _ in real)
            end = max(b for _, b in real)
        finished = _parse_instant(s.get("finished_at"))
        if end is not None and finished and end < finished <= end + dt.timedelta(hours=2):
            end = finished  # the session was closed after its last set
        if (start is None or end is None) and finished and duration_s > 0:
            end, start = finished, finished - dt.timedelta(seconds=duration_s)
        if start is None or end is None:
            first_time = next((e.get("entry_time") for e in exercises if e.get("entry_time")), None)
            if first_time and duration_s > 0:
                start = _local_to_utc(date, first_time, exercises[0].get("record_timezone") or self.tz)
                end = start + dt.timedelta(seconds=duration_s)
            else:
                synthetic = self._synthetic_length(exercises)
                length = duration_s if duration_s > 0 else synthetic
                if length <= 0:
                    return "ni durée ni horodatage"
                start, end = self.noon_window(date, length)
        if end <= start:
            return "fenêtre horaire invalide"

        types = [health_activity_type(e, n) for e, n in zip(exercises, names)]
        cals = [_calories(e) for e in exercises]
        dists = [_finite(e.get("distance")) for e in exercises]
        avg_hrs = [_finite(e.get("avg_heart_rate")) for e in exercises if _finite(e.get("avg_heart_rate"))]
        max_hrs = [_finite(e.get("max_heart_rate")) for e in exercises if _finite(e.get("max_heart_rate"))]
        dist_km = sum(d for d in dists if d) if any(dists) else None
        lines = [exercise_summary(n, e) for e, n in zip(exercises, names)]
        notes = (s.get("notes") or "").strip()
        act = PlannedActivity(
            key=f"preset-{s['id']}",
            kind="preset",
            title=s.get("name") or "Workout",
            health_type=session_activity_type(types),
            start=start,
            end=end,
            calories=round(sum(c for c in cals if c)) if any(cals) else None,
            distance_m=dist_km * 1000 if dist_km else None,
            avg_hr=round(sum(avg_hrs) / len(avg_hrs)) if avg_hrs else None,
            max_hr=round(max(max_hrs)) if max_hrs else None,
            description="\n".join([*(line for line in lines if line), *([notes] if notes else [])]),
        )
        if act.is_strength:
            act.sets = self._build_sets(exercises, names, start, end)
        act.fingerprint = content_hash(self._fingerprint_source(s))
        return act

    # -- sets / timeline ------------------------------------------------------

    @staticmethod
    def _fingerprint_source(s: dict[str, Any]) -> Any:
        drop = {"created_at", "revision", "activity_details", "images", "instructions"}

        def clean(o: Any) -> Any:
            if isinstance(o, dict):
                return {k: clean(v) for k, v in o.items() if k not in drop}
            if isinstance(o, list):
                return [clean(v) for v in o]
            return o

        return clean(s)

    def _real_set_times(self, entry: dict[str, Any]) -> list[tuple[dt.datetime, dt.datetime]]:
        out = []
        for st in entry.get("sets") or []:
            started = _parse_instant(st.get("started_at"))
            completed = _parse_instant(st.get("completed_at"))
            dur = _finite(st.get("duration"))
            if completed and dur and dur > 0:
                from_dur = completed - dt.timedelta(seconds=dur)
                if not started or from_dur < started:
                    started = from_dur
            if started and completed and completed > started:
                out.append((started, completed))
        return out

    def _set_seconds(self, st: dict[str, Any]) -> float:
        dur = _finite(st.get("duration"))
        return dur if dur and dur > 0 else float(self.cfg.default_set_seconds)

    def _rest_seconds(self, st: dict[str, Any]) -> float:
        rest = _finite(st.get("rest_time"))
        return rest if rest is not None and rest >= 0 else float(self.cfg.default_rest_seconds)

    def _synthetic_length(self, exercises: list[dict[str, Any]]) -> float:
        total = 0.0
        all_sets = [st for e in exercises for st in (e.get("sets") or [])]
        for i, st in enumerate(all_sets):
            total += self._set_seconds(st) + (self._rest_seconds(st) if i < len(all_sets) - 1 else 0)
        return total

    def _build_sets(self, entries: list[dict[str, Any]], names: list[str], start: dt.datetime, end: dt.datetime) -> list[PlannedSet]:
        flat: list[tuple[str, dict[str, Any]]] = []
        for e, n in zip(entries, names):
            for st in sorted(e.get("sets") or [], key=lambda x: x.get("set_number") or 0):
                flat.append((n, st))
        if not flat:
            return []

        # Use the recorded times when every set has them.
        timed: list[tuple[dt.datetime, dt.datetime]] = []
        for _, st in flat:
            t = self._real_set_times({"sets": [st]})
            if not t:
                timed = []
                break
            timed.append(t[0])

        result: list[PlannedSet] = []
        if timed:
            for i, ((n, st), (a, b)) in enumerate(zip(flat, timed)):
                nxt = timed[i + 1][0] if i + 1 < len(timed) else None
                rest = max(0.0, (nxt - b).total_seconds()) if nxt else 0.0
                result.append(self._planned_set(n, st, a, b, rest))
            return result

        # Otherwise lay the sets out from the start, scaled to fit the window.
        actives = [self._set_seconds(st) for _, st in flat]
        rests = [self._rest_seconds(st) if i < len(flat) - 1 else 0.0 for i, (_, st) in enumerate(flat)]
        total = sum(actives) + sum(rests)
        window = (end - start).total_seconds()
        scale = window / total if total > window > 0 else 1.0
        cursor = start
        for (n, st), active, rest in zip(flat, actives, rests):
            a = cursor
            b = a + dt.timedelta(seconds=active * scale)
            result.append(self._planned_set(n, st, a, b, rest * scale))
            cursor = b + dt.timedelta(seconds=rest * scale)
        return result

    def _planned_set(self, name: str, st: dict[str, Any], a: dt.datetime, b: dt.datetime, rest: float) -> PlannedSet:
        reps = st.get("reps")
        weight = _finite(st.get("weight"))
        return PlannedSet(
            exercise_name=name,
            garmin=self.mapper.resolve(name),
            reps=int(reps) if isinstance(reps, (int, float)) and reps >= 0 else None,
            weight_kg=weight if weight and weight > 0 else None,
            start=a,
            end=b,
            rest_after=rest,
        )


# ---------------------------------------------------------------------------
# FIT encoding (official Garmin FIT SDK)
# ---------------------------------------------------------------------------


def _fit_exercise_ids(g: GarminExercise) -> tuple[int, int | None]:
    from garmin_fit_sdk import Profile

    types = Profile["types"]
    if not g.category:
        return 65534, None  # unknown
    cat_lower = g.category.lower()
    cat_num = next((k for k, v in types["exercise_category"].items() if v == cat_lower), None)
    if cat_num is None:
        return 65534, None
    sub = None
    if g.exercise:
        names = types.get(f"{cat_lower}_exercise_name", {})
        wanted = {g.exercise.lower(), g.exercise.lower().lstrip("_")}
        sub = next((k for k, v in names.items() if v in wanted), None)
    return cat_num, sub


def stable_serial(key: str) -> int:
    return int(hashlib.sha1(key.encode()).hexdigest()[:8], 16) or 1


def encode_fit(act: PlannedActivity, cfg: Config) -> bytes:
    from garmin_fit_sdk import Encoder, Profile

    M = Profile["mesg_num"]
    sport, sub_sport = fit_sport(act.health_type)
    elapsed = (act.end - act.start).total_seconds()
    local_offset = act.start.astimezone(ZoneInfo(cfg.timezone or "UTC")).utcoffset() or dt.timedelta()

    enc = Encoder()
    file_id = {
        "mesg_num": M["FILE_ID"],
        "type": "activity",
        "manufacturer": cfg.fit_manufacturer,
        "serial_number": stable_serial(act.key),
        "time_created": act.start,
        "product_name": "SparkyFitness",
    }
    if cfg.fit_product is not None:
        file_id["product"] = cfg.fit_product
    enc.write_mesg(file_id)
    device_info = {
        "mesg_num": M["DEVICE_INFO"],
        "timestamp": act.start,
        "device_index": 0,
        "manufacturer": cfg.fit_manufacturer,
        "serial_number": stable_serial(act.key),
        "product_name": "SparkyFitness",
        "software_version": 1.0,
    }
    if cfg.fit_product is not None:
        device_info["product"] = cfg.fit_product
    enc.write_mesg(device_info)
    enc.write_mesg({"mesg_num": M["EVENT"], "timestamp": act.start, "event": "timer", "event_type": "start", "event_group": 0})

    # Two records so the activity has a timeline (no invented heart rate).
    rec_start = {"mesg_num": M["RECORD"], "timestamp": act.start}
    rec_end = {"mesg_num": M["RECORD"], "timestamp": act.end}
    if act.distance_m:
        rec_start["distance"] = 0.0
        rec_end["distance"] = act.distance_m
    enc.write_mesg(rec_start)
    enc.write_mesg(rec_end)

    set_index = 0
    for s in act.sets:
        cat, sub = _fit_exercise_ids(s.garmin)
        active = {
            "mesg_num": M["SET"],
            "timestamp": s.end,
            "start_time": s.start,
            "duration": max(1.0, (s.end - s.start).total_seconds()),
            "set_type": "active",
            "category": [cat],
            "message_index": set_index,
        }
        set_index += 1
        if sub is not None:
            active["category_subtype"] = [sub]
        if s.reps is not None:
            active["repetitions"] = s.reps
        if s.weight_kg is not None:
            active["weight"] = s.weight_kg
            active["weight_display_unit"] = "pound" if cfg.weight_unit == "lb" else "kilogram"
        enc.write_mesg(active)
        if s.rest_after > 0:
            enc.write_mesg({
                "mesg_num": M["SET"],
                "timestamp": s.end + dt.timedelta(seconds=s.rest_after),
                "start_time": s.end,
                "duration": s.rest_after,
                "set_type": "rest",
                "message_index": set_index,
            })
            set_index += 1

    enc.write_mesg({"mesg_num": M["EVENT"], "timestamp": act.end, "event": "timer", "event_type": "stop_all", "event_group": 0})

    summary: dict[str, Any] = {
        "timestamp": act.end,
        "start_time": act.start,
        "total_elapsed_time": elapsed,
        "total_timer_time": elapsed,
        "sport": sport,
        "sub_sport": sub_sport,
        "event": "lap",
        "event_type": "stop",
    }
    if act.calories:
        summary["total_calories"] = act.calories
    if act.distance_m:
        summary["total_distance"] = act.distance_m
    if act.avg_hr:
        summary["avg_heart_rate"] = act.avg_hr
    if act.max_hr:
        summary["max_heart_rate"] = act.max_hr

    enc.write_mesg({"mesg_num": M["LAP"], "message_index": 0, **summary})
    enc.write_mesg({
        "mesg_num": M["SESSION"], "message_index": 0, **summary,
        "event": "session", "first_lap_index": 0, "num_laps": 1, "trigger": "activity_end",
    })
    enc.write_mesg({
        "mesg_num": M["ACTIVITY"],
        "timestamp": act.end,
        "total_timer_time": elapsed,
        "num_sessions": 1,
        "type": "manual",
        "event": "activity",
        "event_type": "stop",
        "local_timestamp": int((act.end + local_offset).timestamp()) - 631065600,
    })
    return enc.close()


# ---------------------------------------------------------------------------
# Garmin workouts from Sparky presets
# ---------------------------------------------------------------------------


def _step_type(key: str, sid: int, order: int) -> dict[str, Any]:
    return {"stepTypeId": sid, "stepTypeKey": key, "displayOrder": order}


_COND = {
    "lap.button": {"conditionTypeId": 1, "conditionTypeKey": "lap.button", "displayOrder": 1, "displayable": True},
    "time": {"conditionTypeId": 2, "conditionTypeKey": "time", "displayOrder": 2, "displayable": True},
    "distance": {"conditionTypeId": 3, "conditionTypeKey": "distance", "displayOrder": 3, "displayable": True},
    "reps": {"conditionTypeId": 10, "conditionTypeKey": "reps", "displayOrder": 10, "displayable": True},
    "iterations": {"conditionTypeId": 7, "conditionTypeKey": "iterations", "displayOrder": 7, "displayable": False},
}
_NO_TARGET = {"workoutTargetTypeId": 1, "workoutTargetTypeKey": "no.target", "displayOrder": 1}


def _exercise_step(g: GarminExercise, name: str, st: dict[str, Any]) -> dict[str, Any]:
    reps = st.get("reps")
    dur = _finite(st.get("duration"))
    dist = _finite(st.get("distance"))
    if reps:
        cond, value = "reps", float(reps)
    elif dur and dur > 0:
        cond, value = "time", float(dur)
    elif dist and dist > 0:
        cond, value = "distance", float(dist) * 1000
    else:
        cond, value = "lap.button", None
    step: dict[str, Any] = {
        "type": "ExecutableStepDTO",
        "stepType": _step_type("interval", 3, 3),
        "endCondition": _COND[cond],
        "targetType": _NO_TARGET,
        "description": name[:512],
    }
    if value is not None:
        step["endConditionValue"] = value
    if g.category:
        step["category"] = g.category
        step["exerciseName"] = g.exercise or None
    weight = _finite(st.get("weight"))
    if weight and weight > 0:
        # Garmin reads weightValue as kilograms (sending grams showed 90 718 kg).
        # Sparky stores kg; full precision so 200 lb comes back as exactly 200.
        step["weightValue"] = round(weight, 6)
        step["weightUnit"] = {"unitId": 8, "unitKey": "kilogram", "factor": 1000.0}
    return step


def _rest_step(seconds: float | None) -> dict[str, Any]:
    step = {"type": "ExecutableStepDTO", "stepType": _step_type("rest", 5, 5), "targetType": _NO_TARGET}
    if seconds and seconds > 0:
        step.update(endCondition=_COND["time"], endConditionValue=float(seconds))
    else:
        step.update(endCondition=_COND["lap.button"])
    return step


def _repeat(iterations: int, steps: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "type": "RepeatGroupDTO",
        "stepType": _step_type("repeat", 6, 6),
        "numberOfIterations": iterations,
        "endCondition": _COND["iterations"],
        "endConditionValue": float(iterations),
        "smartRepeat": False,
        "skipLastRestStep": True,
        "workoutSteps": steps,
    }


def _set_sig(st: dict[str, Any]) -> tuple[Any, ...]:
    return (st.get("reps"), st.get("weight"), st.get("duration"), st.get("distance"), st.get("rest_time"))


def _number_steps(steps: list[dict[str, Any]], counter: list[int], child: int | None = None) -> None:
    for step in steps:
        counter[0] += 1
        step["stepOrder"] = counter[0]
        if child is not None:
            step["childStepId"] = child
        if step["type"] == "RepeatGroupDTO":
            counter[1] += 1
            step["childStepId"] = counter[1]
            _number_steps(step["workoutSteps"], counter, counter[1])


def build_workout(preset: dict[str, Any], mapper: ExerciseMapper, cfg: Config) -> dict[str, Any]:
    exercises = list(preset.get("exercises") or [])
    exercises.sort(key=lambda e: (e.get("sort_order") is None, e.get("sort_order") or 0))

    # Group consecutive exercises sharing a superset_group.
    blocks: list[list[dict[str, Any]]] = []
    for ex in exercises:
        grp = ex.get("superset_group")
        if grp is not None and blocks and blocks[-1][0].get("superset_group") == grp:
            blocks[-1].append(ex)
        else:
            blocks.append([ex])

    steps: list[dict[str, Any]] = []
    est = 0.0
    for block in blocks:
        resolved = [(ex, mapper.resolve(ex.get("exercise_name") or "")) for ex in block]
        sets_per = [sorted(ex.get("sets") or [{}], key=lambda s: s.get("set_number") or 0) for ex in block]
        uniform = all(len({_set_sig(s) for s in sets}) == 1 for sets in sets_per)

        if len(block) > 1 and uniform and len({len(s) for s in sets_per}) == 1:
            # Superset: one repeat containing each exercise, then the rest.
            inner = [_exercise_step(g, ex.get("exercise_name") or "", sets_per[i][0]) for i, (ex, g) in enumerate(resolved)]
            rest = _finite(sets_per[-1][0].get("rest_time"))
            inner.append(_rest_step(rest if rest is not None else cfg.default_rest_seconds))
            steps.append(_repeat(len(sets_per[0]), inner))
            est += len(sets_per[0]) * (len(block) * cfg.default_set_seconds + (rest or cfg.default_rest_seconds))
            continue

        for (ex, g), sets in zip(resolved, sets_per):
            name = ex.get("exercise_name") or ""
            # Runs of identical sets become one repeat group ("N sets").
            runs: list[list[dict[str, Any]]] = []
            for st in sets:
                if runs and _set_sig(runs[-1][0]) == _set_sig(st):
                    runs[-1].append(st)
                else:
                    runs.append([st])
            for run in runs:
                st = run[0]
                rest = _finite(st.get("rest_time"))
                rest = rest if rest is not None else cfg.default_rest_seconds
                ex_step = _exercise_step(g, name, st)
                if len(run) > 1:
                    steps.append(_repeat(len(run), [ex_step, _rest_step(rest)]))
                else:
                    steps.extend([ex_step, _rest_step(rest)])
                est += len(run) * ((_finite(st.get("duration")) or cfg.default_set_seconds) + rest)

    # Drop a trailing rest step at the very end of the workout.
    if steps and steps[-1]["type"] == "ExecutableStepDTO" and steps[-1]["stepType"]["stepTypeKey"] == "rest":
        steps.pop()

    _number_steps(steps, [0, 0])
    sport = {"sportTypeId": 5, "sportTypeKey": "strength_training", "displayOrder": 5}
    desc = (preset.get("description") or "").strip()
    return {
        "workoutName": f"{cfg.workout_name_prefix}{preset.get('name') or 'Workout'}"[:80],
        "description": (desc + ("\n" if desc else "") + "Importé depuis SparkyFitness")[:1024],
        "sportType": sport,
        "estimatedDurationInSecs": int(est),
        "workoutSegments": [{"segmentOrder": 1, "sportType": sport, "workoutSteps": steps}],
    }


# ---------------------------------------------------------------------------
# Garmin Connect
# ---------------------------------------------------------------------------


def garmin_client(cfg: Config, interactive: bool = False):
    from garminconnect import Garmin, GarminConnectTooManyRequestsError

    Path(cfg.garmin_tokenstore).mkdir(parents=True, exist_ok=True)
    try:
        api = Garmin(is_cn=cfg.garmin_is_cn)
        api.login(cfg.garmin_tokenstore)
        return api
    except GarminConnectTooManyRequestsError:
        raise SystemExit("Garmin limite les requêtes (429). Réessayez plus tard.")
    except Exception as exc:  # no or expired tokens
        log.debug("Pas de jetons Garmin valides: %s", exc)
    email = cfg.garmin_email
    password = cfg.garmin_password
    if interactive:
        from getpass import getpass

        email = email or input("Email Garmin: ").strip()
        password = password or getpass("Mot de passe Garmin: ")
    if not email or not password:
        raise SystemExit("Pas de session Garmin. Lancez d'abord: python sparky2garmin.py login")
    api = Garmin(
        email=email,
        password=password,
        is_cn=cfg.garmin_is_cn,
        prompt_mfa=(lambda: input("Code MFA Garmin: ").strip()) if interactive else None,
    )
    api.login(cfg.garmin_tokenstore)
    return api


def _find_activity_id(api, act: PlannedActivity, tries: int = 6) -> int | None:
    day_local = act.start.astimezone(ZoneInfo("UTC")).date()
    for attempt in range(tries):
        for day in {day_local - dt.timedelta(days=1), day_local, day_local + dt.timedelta(days=1)}:
            try:
                items = api.get_activities_by_date(day.isoformat(), day.isoformat()) or []
            except Exception:
                items = []
            for item in items:
                gmt = item.get("startTimeGMT")
                if not gmt:
                    continue
                t = dt.datetime.fromisoformat(gmt.replace(" ", "T")).replace(tzinfo=dt.timezone.utc)
                if abs((t - act.start).total_seconds()) <= 90:
                    return int(item["activityId"])
        time.sleep(5 if attempt < tries - 1 else 0)
    return None


def upload_activity(api, act: PlannedActivity, cfg: Config) -> tuple[int | None, str]:
    from garminconnect import GarminConnectConnectionError

    data = encode_fit(act, cfg)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / f"sparky_{act.key}.fit"
        path.write_bytes(data)
        try:
            if cfg.use_import_endpoint:
                result = api.import_activity(str(path))
            else:
                result = api.upload_activity(str(path))
        except GarminConnectConnectionError as exc:
            if "409" in str(exc) or "duplicate" in str(exc).lower():
                return _find_activity_id(api, act, tries=2), "doublon détecté par Garmin"
            raise
    detail = (result or {}).get("detailedImportResult", result or {})
    failures = detail.get("failures") or []
    if failures:
        msgs = "; ".join(
            m.get("content", "") for f in failures for m in (f.get("messages") or [])
        ) or str(failures)
        if "duplicate" in msgs.lower():
            return _find_activity_id(api, act, tries=2), "doublon détecté par Garmin"
        raise RuntimeError(f"Garmin a refusé le fichier: {msgs}")
    successes = detail.get("successes") or []
    activity_id = successes[0].get("internalId") if successes else None
    if not activity_id:
        activity_id = _find_activity_id(api, act)
    if activity_id:
        title = f"{cfg.activity_name_prefix}{act.title}"
        try:
            fields: dict[str, Any] = {"activityName": title}
            if act.description:
                fields["description"] = act.description[:2000]
            api.update_activity(activity_id, fields)
        except Exception as exc:
            log.warning("Activité %s créée mais renommage impossible: %s", activity_id, exc)
    return activity_id, "ok"


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def resolve_timezone(cfg: Config, sparky: SparkyClient | None) -> str:
    if cfg.weight_unit not in {"kg", "lb"}:
        cfg.weight_unit = (sparky.weight_unit() if sparky else None) or "kg"
    if cfg.timezone:
        return cfg.timezone
    tz = sparky.timezone() if sparky else None
    cfg.timezone = tz or "UTC"
    return cfg.timezone


def cmd_login(cfg: Config, _args) -> int:
    api = garmin_client(cfg, interactive=True)
    print(f"Connecté à Garmin Connect ({api.get_full_name() or 'compte'}). Jetons enregistrés dans {cfg.garmin_tokenstore}")
    return 0


def cmd_check(cfg: Config, _args) -> int:
    sparky = SparkyClient(cfg)
    me = sparky.whoami()
    print(f"SparkyFitness OK: utilisateur {me.get('activeUserFullName') or me.get('activeUserId')}")
    print(f"Fuseau horaire utilisé: {resolve_timezone(cfg, sparky)}")
    api = garmin_client(cfg)
    print(f"Garmin Connect OK: {api.get_full_name()}")
    return 0


def cmd_activities(cfg: Config, args) -> int:
    sparky = SparkyClient(cfg)
    tz = resolve_timezone(cfg, sparky)
    state = State(cfg.state_path)
    mapper = ExerciseMapper(cfg.exercise_map_path)
    since = dt.date.fromisoformat(args.since) if args.since else dt.date.today() - dt.timedelta(days=cfg.lookback_days)
    sessions = sparky.sessions_since(since)
    planned, skipped = Planner(cfg, tz, mapper).plan(sessions)
    log.info("%d séances lues depuis le %s, %d éligibles, %d ignorées", len(sessions), since, len(planned), len(skipped))
    for reason in skipped:
        log.debug("ignorée: %s", reason)

    api = None if args.dry_run else garmin_client(cfg)
    created = updated = unchanged = errors = 0
    for act in sorted(planned, key=lambda a: a.start):
        known = state.activities.get(act.key)
        label = f"{act.start.astimezone(ZoneInfo(tz)):%Y-%m-%d %H:%M} {act.title} [{act.health_type}, {len(act.sets)} séries]"
        if known and known.get("fingerprint") == act.fingerprint and not args.force:
            unchanged += 1
            continue
        if known and not (args.update_changed or args.force):
            unchanged += 1
            log.debug("modifiée dans Sparky mais déjà envoyée (utilisez --update-changed): %s", label)
            continue
        if args.dry_run:
            print(f"[simulation] {'mettrait à jour' if known else 'créerait'}: {label}")
            if args.save_fit:
                out = Path(args.save_fit) / f"{act.key}.fit"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(encode_fit(act, cfg))
            continue
        try:
            if known and known.get("garmin_activity_id"):
                try:
                    api.delete_activity(str(known["garmin_activity_id"]))
                except Exception as exc:
                    log.warning("Suppression de l'ancienne activité %s impossible: %s", known["garmin_activity_id"], exc)
            activity_id, note = upload_activity(api, act, cfg)
            state.activities[act.key] = {
                "garmin_activity_id": activity_id,
                "fingerprint": act.fingerprint,
                "title": act.title,
                "start": act.start.isoformat(),
                "synced_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            state.save()
            if known:
                updated += 1
            else:
                created += 1
            print(f"✔ {label} -> Garmin {activity_id or '?'} ({note})")
        except Exception as exc:
            errors += 1
            print(f"✘ {label}: {exc}")
    print(f"Activités: {created} créées, {updated} mises à jour, {unchanged} déjà à jour, {len(skipped)} ignorées, {errors} erreurs")
    report_mapping(mapper)
    return 1 if errors else 0


def cmd_workouts(cfg: Config, args) -> int:
    sparky = SparkyClient(cfg)
    state = State(cfg.state_path)
    mapper = ExerciseMapper(cfg.exercise_map_path)
    presets = sparky.workout_presets()
    if not args.include_shared:
        me = sparky.whoami().get("activeUserId")
        presets = [p for p in presets if not me or p.get("user_id") == me]
    if args.name:
        presets = [p for p in presets if args.name.lower() in (p.get("name") or "").lower()]
    api = None if args.dry_run else garmin_client(cfg)
    created = updated = unchanged = errors = 0
    for preset in presets:
        key = str(preset["id"])
        if not preset.get("exercises"):
            continue
        workout = build_workout(preset, mapper, cfg)
        fp = content_hash(workout)
        known = state.workouts.get(key)
        if known and known.get("fingerprint") == fp and not args.force:
            unchanged += 1
            continue
        if args.dry_run:
            print(f"[simulation] {'mettrait à jour' if known else 'créerait'} l'entraînement: {workout['workoutName']}")
            if args.verbose:
                print(json.dumps(workout, indent=2, ensure_ascii=False))
            continue
        try:
            garmin_id = known.get("garmin_workout_id") if known else None
            if garmin_id:
                try:
                    api.update_workout(garmin_id, workout)
                    updated += 1
                except Exception as exc:
                    if "404" not in str(exc):
                        raise
                    garmin_id = None  # deleted on Garmin: recreate
            if not garmin_id:
                result = api.upload_workout(workout)
                garmin_id = (result or {}).get("workoutId")
                created += 1
            state.workouts[key] = {
                "garmin_workout_id": garmin_id,
                "fingerprint": fp,
                "name": workout["workoutName"],
                "synced_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
            state.save()
            print(f"✔ {workout['workoutName']} -> entraînement Garmin {garmin_id}")
        except Exception as exc:
            errors += 1
            print(f"✘ {workout['workoutName']}: {exc}")
    print(f"Entraînements: {created} créés, {updated} mis à jour, {unchanged} déjà à jour, {errors} erreurs")
    report_mapping(mapper)
    return 1 if errors else 0


# ---------------------------------------------------------------------------
# Schedule: Sparky weekly workout plans -> Garmin calendar
# ---------------------------------------------------------------------------


def _sparky_weekday(day: dt.date) -> int:
    """Sparky's day_of_week: 0 = Sunday ... 6 = Saturday."""
    return (day.weekday() + 1) % 7


def _upsert_garmin_workout(api, bucket: dict[str, Any], key: str, workout: dict[str, Any], dry_run: bool) -> int | None:
    """Create or update one Garmin workout tracked under bucket[key]; returns its id."""
    fp = content_hash(workout)
    known = bucket.get(key) or {}
    garmin_id = known.get("garmin_workout_id")
    if garmin_id and known.get("fingerprint") == fp:
        return garmin_id
    if dry_run:
        print(f"[simulation] {'mettrait à jour' if garmin_id else 'créerait'} l'entraînement: {workout['workoutName']}")
        return garmin_id or -1
    if garmin_id:
        try:
            api.update_workout(garmin_id, workout)
        except Exception as exc:
            if "404" not in str(exc):
                raise
            garmin_id = None
    if not garmin_id:
        garmin_id = (api.upload_workout(workout) or {}).get("workoutId")
    bucket[key] = {"garmin_workout_id": garmin_id, "fingerprint": fp, "name": workout["workoutName"],
                   "synced_at": dt.datetime.now(dt.timezone.utc).isoformat()}
    return garmin_id


def _schedule_id(result: Any) -> int | None:
    if isinstance(result, dict):
        for k in ("workoutScheduleId", "scheduleId", "id"):
            if result.get(k):
                return result[k]
    return None


def planned_sessions(plans: list[dict[str, Any]], first: dt.date, last: dt.date) -> tuple[list[dict[str, Any]], list[str]]:
    """Dated sessions of the active weekly plans between first and last (inclusive)."""
    sessions, notes = [], []
    for plan in plans:
        if plan.get("is_active") is False:
            continue
        name = plan.get("plan_name") or "Plan"
        if plan.get("schedule_type") == "sequential":
            notes.append(f"plan séquentiel '{name}': pas de jours fixes, non planifié dans Garmin")
            continue
        start = dt.date.fromisoformat(str(plan.get("start_date") or first.isoformat())[:10])
        end = dt.date.fromisoformat(str(plan["end_date"])[:10]) if plan.get("end_date") else None
        groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for a in plan.get("assignments") or []:
            if a.get("day_of_week") is None:
                continue
            groups.setdefault((int(a["day_of_week"]), int(a.get("session_index") or 0)), []).append(a)
        day = max(first, start)
        while day <= last and (end is None or day <= end):
            for (weekday, session_index), group in sorted(groups.items()):
                if weekday == _sparky_weekday(day):
                    sessions.append({"date": day, "plan": plan, "session_index": session_index, "assignments": group})
            day += dt.timedelta(days=1)
    return sessions, notes


def cmd_schedule(cfg: Config, args) -> int:
    sparky = SparkyClient(cfg)
    tz = resolve_timezone(cfg, sparky)
    state = State(cfg.state_path)
    mapper = ExerciseMapper(cfg.exercise_map_path)
    today = dt.datetime.now(ZoneInfo(tz)).date()
    last = today + dt.timedelta(days=args.days if args.days is not None else cfg.schedule_days)
    sessions, notes = planned_sessions(sparky.workout_plans(), today, last)
    for note in notes:
        print(f"ℹ {note}")

    api = None if args.dry_run else garmin_client(cfg)
    errors = 0
    wanted: dict[str, dict[str, Any]] = {}  # "date|garmin_workout_id" -> info
    for sess in sessions:
        plan = sess["plan"]
        presets = [a for a in sess["assignments"] if a.get("workout_preset_id")]
        singles = [a for a in sess["assignments"] if not a.get("workout_preset_id") and a.get("exercise_id")]
        try:
            targets: list[tuple[int | None, str]] = []
            for a in presets:
                pid = str(a["workout_preset_id"])
                gid = (state.workouts.get(pid) or {}).get("garmin_workout_id")
                if not gid:  # preset not synced yet (e.g. shared preset): send it now
                    preset = sparky.workout_preset(pid)
                    gid = _upsert_garmin_workout(api, state.workouts, pid, build_workout(preset, mapper, cfg), args.dry_run)
                targets.append((gid, a.get("workout_preset_name") or f"preset {pid}"))
            if singles:
                pseudo = {
                    "name": singles[0].get("session_name") or plan.get("plan_name") or "Séance",
                    "description": f"Plan SparkyFitness: {plan.get('plan_name', '')}",
                    "exercises": [
                        {"exercise_name": a.get("exercise_name") or "", "sets": a.get("sets") or [],
                         "superset_group": None, "sort_order": a.get("sort_order")}
                        for a in singles
                    ],
                }
                key = f"{plan['id']}:{sess['date'].weekday()}:{sess['session_index']}"
                gid = _upsert_garmin_workout(api, state.plan_workouts, key, build_workout(pseudo, mapper, cfg), args.dry_run)
                targets.append((gid, pseudo["name"]))
            for gid, label in targets:
                if gid:
                    wanted[f"{sess['date'].isoformat()}|{gid}"] = {"date": sess["date"].isoformat(), "workout": gid, "label": label}
        except Exception as exc:
            errors += 1
            print(f"✘ {sess['date']} {plan.get('plan_name')}: {exc}")
        if not args.dry_run:
            state.save()

    added = removed = kept = 0
    for key, info in sorted(wanted.items()):
        if key in state.schedule:
            kept += 1
            continue
        if args.dry_run:
            print(f"[simulation] planifierait {info['date']}: {info['label']}")
            continue
        try:
            sid = _schedule_id(api.schedule_workout(info["workout"], info["date"]))
            state.schedule[key] = {**info, "schedule_id": sid}
            state.save()
            added += 1
            print(f"✔ {info['date']} {info['label']} -> calendrier Garmin")
        except Exception as exc:
            errors += 1
            print(f"✘ {info['date']} {info['label']}: {exc}")

    # Upcoming sessions we placed that the plan no longer has: take them off.
    for key, info in sorted(state.schedule.items()):
        if key in wanted or info["date"] < today.isoformat() or info["date"] > last.isoformat():
            continue
        if args.dry_run:
            print(f"[simulation] retirerait {info['date']}: {info.get('label')}")
            continue
        try:
            if info.get("schedule_id"):
                api.unschedule_workout(info["schedule_id"])
            del state.schedule[key]
            state.save()
            removed += 1
            print(f"✔ retiré du calendrier: {info['date']} {info.get('label')}")
        except Exception as exc:
            errors += 1
            print(f"✘ retrait {info['date']} {info.get('label')}: {exc}")

    # Forget past entries so the state file stays small.
    for key in [k for k, v in state.schedule.items() if v["date"] < (today - dt.timedelta(days=60)).isoformat()]:
        del state.schedule[key]
    if not args.dry_run:
        state.save()
    print(f"Calendrier ({today} au {last}): {added} ajoutés, {removed} retirés, {kept} déjà en place, {errors} erreurs")
    return 1 if errors else 0


# ---------------------------------------------------------------------------
# Weigh-ins: Sparky check-in measurements -> Garmin weight / body composition
# ---------------------------------------------------------------------------


def _pos(v: Any) -> float | None:
    f = _finite(v)
    return f if f is not None and f > 0 else None


def weigh_in_values(row: dict[str, Any]) -> dict[str, float] | None:
    """What Garmin can store from one Sparky check-in row (kg, %, kcal)."""
    weight = _pos(row.get("weight"))
    if weight is None or not 20 <= weight <= 400:
        return None
    values: dict[str, float] = {"weight": round(weight, 3)}
    for src, dst in (("body_fat_percentage", "percent_fat"), ("body_water_percentage", "percent_hydration"),
                     ("bone_mass_kg", "bone_mass"), ("muscle_mass_kg", "muscle_mass"), ("bmr", "basal_met")):
        v = _pos(row.get(src))
        if v is not None:
            values[dst] = round(v, 2)
    height = _pos(row.get("height"))
    if height and 100 <= height <= 250:  # cm
        values["bmi"] = round(weight / (height / 100) ** 2, 1)
    return values


# The library writes FIT fields with int(value * scale), which truncates
# (90.718 kg -> 90.71). Round to each field's resolution and add a hair so
# the truncation lands on the rounded value.
_FIT_SCALE = {"weight": 100, "percent_fat": 100, "percent_hydration": 100, "bone_mass": 100,
              "muscle_mass": 100, "basal_met": 4, "bmi": 10}


def _fit_safe(values: dict[str, float]) -> dict[str, float]:
    out = {}
    for k, v in values.items():
        scale = _FIT_SCALE.get(k)
        out[k] = (round(v * scale) + 0.01) / scale if scale else v
    return out


def _garmin_day_weights_kg(api, day: str) -> list[tuple[float, Any]]:
    """(kg, samplePk) of the weigh-ins Garmin already has on that day."""
    data = api.get_daily_weigh_ins(day) or {}
    out = []
    for w in data.get("dateWeightList") or []:
        raw = _finite(w.get("weight"))
        if raw is None:
            continue
        out.append((raw / 1000.0 if raw > 1000 else raw, w.get("samplePk")))  # Garmin returns grams
    return out


def _weigh_in_time(row: dict[str, Any], day: str, tz: str) -> str:
    """Local naive ISO time for the weigh-in: when it was saved that day, else 08:00."""
    saved = _parse_instant(row.get("updated_at"))
    if saved:
        local = saved.astimezone(ZoneInfo(tz))
        if local.date().isoformat() == day:
            return local.replace(tzinfo=None, microsecond=0).isoformat()
    return f"{day}T08:00:00"


def cmd_weight(cfg: Config, args) -> int:
    sparky = SparkyClient(cfg)
    tz = resolve_timezone(cfg, sparky)
    state = State(cfg.state_path)
    today = dt.datetime.now(ZoneInfo(tz)).date()
    since = dt.date.fromisoformat(args.since) if args.since else today - dt.timedelta(days=cfg.lookback_days)
    rows: dict[str, dict[str, Any]] = {}
    for row in sparky.check_ins(since, today):  # newest first: keep the first row per day
        rows.setdefault(str(row.get("entry_date"))[:10], row)

    api = None if args.dry_run else garmin_client(cfg)
    sent = updated = present = errors = 0
    for day in sorted(rows):
        values = weigh_in_values(rows[day])
        if not values:
            continue
        fp = content_hash(values)
        known = state.weights.get(day)
        if known and known.get("fingerprint") == fp and not args.force:
            continue
        label = f"{day} {values['weight']:g} kg" + (f", {values['percent_fat']:g} % gras" if "percent_fat" in values else "")
        if args.dry_run:
            print(f"[simulation] enverrait la pesée {label}")
            continue
        try:
            existing = _garmin_day_weights_kg(api, day)
            if known:  # changed in Sparky since we sent it: drop our old weigh-in first
                for kg, pk in existing:
                    if pk and abs(kg - known["weight"]) < 0.05:
                        api.delete_weigh_in(pk, day)
                existing = [(kg, pk) for kg, pk in existing if abs(kg - known["weight"]) >= 0.05]
            if any(abs(kg - values["weight"]) < 0.05 for kg, _ in existing):
                # Same weight already on Garmin (from the scale, Garmin itself, or us): nothing to add.
                state.weights[day] = {"fingerprint": fp, "weight": values["weight"], "note": "déjà présent"}
                state.save()
                present += 1
                continue
            api.add_body_composition(_weigh_in_time(rows[day], day, tz), **_fit_safe(values))
            state.weights[day] = {"fingerprint": fp, "weight": values["weight"],
                                  "synced_at": dt.datetime.now(dt.timezone.utc).isoformat()}
            state.save()
            updated += bool(known)
            sent += not known
            print(f"✔ pesée {label} -> Garmin")
        except Exception as exc:
            errors += 1
            print(f"✘ pesée {label}: {exc}")
    print(f"Pesées: {sent} envoyées, {updated} mises à jour, {present} déjà sur Garmin, {errors} erreurs")
    return 1 if errors else 0


def cmd_sync(cfg: Config, args) -> int:
    rc = cmd_workouts(cfg, argparse.Namespace(dry_run=args.dry_run, include_shared=False, name=None, force=args.force, verbose=False))
    rc |= cmd_schedule(cfg, argparse.Namespace(dry_run=args.dry_run, days=None))
    rc |= cmd_weight(cfg, argparse.Namespace(dry_run=args.dry_run, since=args.since, force=False))
    rc |= cmd_activities(cfg, argparse.Namespace(dry_run=args.dry_run, since=args.since, update_changed=args.update_changed, save_fit=None, force=args.force))
    return rc


def cmd_map(cfg: Config, args) -> int:
    mapper = ExerciseMapper(cfg.exercise_map_path)
    for name in args.names:
        g = mapper.resolve(name)
        target = f"{g.category}/{g.exercise or '-'}" if g.category else "inconnu"
        print(f"{name!r} -> {g.display} [{target}] ({g.how})")
    if args.search:
        from garminconnect.exercises import find

        for e in find(args.search)[:40]:
            print(f"  {e['name']}  [{e['category']}/{e['exercise']}]")
    return 0


def report_mapping(mapper: ExerciseMapper) -> None:
    if mapper.approximate:
        print("Exercices associés approximativement (à vérifier, corrigeables dans data/exercise_map.json):")
        for name, target in sorted(mapper.approximate.items()):
            print(f"  ~ {name} -> {target}")
    if mapper.unmapped:
        print("Exercices sans équivalent Garmin (affichés comme exercice inconnu):")
        for name in sorted(mapper.unmapped):
            print(f"  ? {name}")


def main(argv: list[str] | None = None) -> int:
    here = Path(__file__).resolve().parent
    load_env_file(Path(os.getenv("ENV_FILE", here / ".env")))

    parser = argparse.ArgumentParser(description="Copie les exercices et workouts SparkyFitness vers Garmin Connect.")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="Connexion Garmin interactive (MFA géré), enregistre les jetons")
    sub.add_parser("check", help="Teste les connexions SparkyFitness et Garmin")

    p = sub.add_parser("activities", help="Envoie les séances terminées comme activités Garmin")
    p.add_argument("--since", help="Date de début YYYY-MM-DD (défaut: LOOKBACK_DAYS jours)")
    p.add_argument("--dry-run", action="store_true", help="N'envoie rien, affiche ce qui serait fait")
    p.add_argument("--update-changed", action="store_true", help="Remplace sur Garmin les séances modifiées dans Sparky")
    p.add_argument("--save-fit", metavar="DOSSIER", help="Avec --dry-run: écrit les fichiers FIT pour inspection")
    p.add_argument("--force", action="store_true", help="Renvoie aussi les séances déjà envoyées (remplace l'activité Garmin)")

    p = sub.add_parser("workouts", help="Envoie les workouts (presets) comme entraînements Garmin")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--name", help="Seulement les presets dont le nom contient ce texte")
    p.add_argument("--include-shared", action="store_true", help="Inclut les presets publics/partagés d'autres utilisateurs")
    p.add_argument("--force", action="store_true", help="Renvoie même si rien n'a changé")

    p = sub.add_parser("schedule", help="Place les séances des plans hebdomadaires Sparky dans le calendrier Garmin")
    p.add_argument("--days", type=int, help="Nombre de jours à planifier à l'avance (défaut: SCHEDULE_DAYS)")
    p.add_argument("--dry-run", action="store_true")

    p = sub.add_parser("weight", help="Envoie les pesées SparkyFitness (poids, % gras, eau, muscle, os, BMR) vers Garmin")
    p.add_argument("--since", help="Date de début YYYY-MM-DD (défaut: LOOKBACK_DAYS jours)")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true", help="Revérifie aussi les jours déjà traités")

    p = sub.add_parser("sync", help="workouts + schedule + weight + activities")
    p.add_argument("--since")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--update-changed", action="store_true")
    p.add_argument("--force", action="store_true", help="Renvoie tout (activités et entraînements)")

    p = sub.add_parser("map", help="Montre l'exercice Garmin choisi pour un nom Sparky")
    p.add_argument("names", nargs="*")
    p.add_argument("--search", help="Cherche dans le catalogue Garmin")

    args = parser.parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
    )
    if not args.verbose:
        logging.getLogger("garminconnect").setLevel(logging.WARNING)
    cfg = Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    handlers = {
        "login": cmd_login, "check": cmd_check, "activities": cmd_activities,
        "workouts": cmd_workouts, "schedule": cmd_schedule, "weight": cmd_weight, "sync": cmd_sync, "map": cmd_map,
    }
    return handlers[args.cmd](cfg, args)


if __name__ == "__main__":
    sys.exit(main())
