"""When does the night scene start, if it follows bedtime? Pure rules, no Home Assistant.

The answer to "is everybody in bed" comes from one entity, written by another app
(see README, "Night that follows bedtime"). Four answers matter:

    in_bed       every adult at home is in bed
    up           somebody at home is up
    nobody_home  nobody to wait for
    None         no answer, or one that is too old: the phone is silent

The rules, for a night planned at midnight:
- all in bed early: a random moment between then and the planned time;
  forgotten again if somebody gets up before it.
- somebody up at the planned time: wait, then 5-20 min after all are in bed,
  at the latest at the limit.
- nobody home, or no answer: the planned time, as without this setting.

Times are epoch seconds. A plan is a small dict so that it can be saved as JSON
and a restart keeps the decision.

Copyright (c) 2026 the_louie
BSD 2-Clause License - see LICENSE file for details
"""

import datetime
from dataclasses import dataclass

IN_BED, UP, NOBODY = "in_bed", "up", "nobody_home"

# The planned night starts 15-10 min before night_start, at random.
PLANNED_FIRST_S = 15 * 60
PLANNED_LAST_S = 10 * 60
# While waiting for people who are up: this long without an answer counts as no
# answer. A restart of Home Assistant leaves the signal empty for a few minutes.
SILENCE_S = 15 * 60

EMPTY = {"waiting": False, "due": None, "silent_since": None, "done": False}
# The night has started. A scene somebody starts by hand afterwards is left alone.
DONE = {**EMPTY, "done": True}


@dataclass(frozen=True)
class Settings:
    entity: str
    earliest: datetime.time
    latest: datetime.time
    latest_new_years_eve: datetime.time
    after_min_s: float
    after_max_s: float


@dataclass(frozen=True)
class Times:
    """One night, in epoch seconds."""

    night: str  # the date of its evening
    earliest: float
    planned_first: float
    planned_last: float
    latest: float


def _since_noon(value: datetime.time) -> int:
    """Seconds since the noon before the night, so that 01:30 comes after 22:00."""
    seconds = value.hour * 3600 + value.minute * 60 + value.second
    return (seconds - 12 * 3600) % (24 * 3600)


def read_settings(raw, night_start: datetime.time, parse) -> Settings | None:
    """The `bedtime_night` setting, or None when it is not there. A bad one raises."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("bedtime_night must be a mapping, got {!r}".format(raw))
    known = {"entity", "earliest", "latest", "latest_new_years_eve", "after_minutes"}
    if set(raw) - known:
        raise ValueError("bedtime_night: unknown settings {}".format(sorted(set(raw) - known, key=str)))
    entity = raw.get("entity")
    if not isinstance(entity, str) or "." not in entity:
        raise ValueError("bedtime_night.entity must be an entity id, got {!r}".format(entity))
    times = {}
    for key in ("earliest", "latest", "latest_new_years_eve"):
        value = raw.get(key, raw.get("latest") if key == "latest_new_years_eve" else None)
        try:
            if not isinstance(value, str):
                raise ValueError("not a quoted time")
            times[key] = parse(value)
        except (ValueError, TypeError) as exc:
            raise ValueError("bedtime_night.{} must be a time like \"22:00\", got {!r}".format(key, value)) from exc
    after = raw.get("after_minutes", [5, 20])
    if (not isinstance(after, list) or len(after) != 2
            or not all(isinstance(m, (int, float)) and not isinstance(m, bool) for m in after)
            or not 0 <= after[0] <= after[1]):
        raise ValueError("bedtime_night.after_minutes must be two numbers, lowest first, got {!r}".format(after))
    start = _since_noon(night_start)
    if not _since_noon(times["earliest"]) < start - PLANNED_FIRST_S:
        raise ValueError("bedtime_night.earliest must be more than 15 min before night_start")
    for key in ("latest", "latest_new_years_eve"):
        if not _since_noon(times[key]) > start:
            raise ValueError("bedtime_night.{} must be after night_start".format(key))
    return Settings(entity, times["earliest"], times["latest"], times["latest_new_years_eve"],
                    after[0] * 60, after[1] * 60)


def times_of(settings: Settings, night_start: datetime.time, now: datetime.datetime) -> Times:
    """The times of the night that `now` belongs to. A night lasts from noon to noon."""
    evening = now.date() if now.hour >= 12 else now.date() - datetime.timedelta(days=1)

    def at(value: datetime.time) -> float:
        day = evening + datetime.timedelta(days=0 if value.hour >= 12 else 1)
        return datetime.datetime.combine(day, value, tzinfo=now.tzinfo).timestamp()

    new_years_eve = (evening.month, evening.day) == (12, 31)
    start = at(night_start)
    return Times(evening.isoformat(), at(settings.earliest), start - PLANNED_FIRST_S, start - PLANNED_LAST_S,
                 at(settings.latest_new_years_eve if new_years_eve else settings.latest))


def step(plan: dict, answer, now: float, times: Times, settings: Settings, pick, planned: bool = False):
    """One look: (the plan from now on, start the night now?, what to log or None).

    `pick(a, b)` is random.uniform. `planned` is True when the ordinary schedule
    says that it is time.
    """
    if now < times.earliest:
        return dict(DONE if planned else EMPTY), planned, None
    if plan["done"] and not planned:
        return plan, False, None
    if plan["waiting"] or planned or now >= times.planned_last:
        return _late(dict(plan), answer, now, times, settings, pick)
    return _early(dict(plan), answer, now, times, pick)


def _early(plan, answer, now, times, pick):
    if answer != IN_BED:
        why = None if plan["due"] is None else "cancelled: {}".format(
            "somebody got up" if answer == UP else "no longer known that all are in bed")
        return dict(EMPTY), False, why
    if plan["due"] is None:
        if now >= times.planned_first:
            return plan, False, None  # the ordinary schedule has it within minutes
        plan["due"] = pick(now, times.planned_first)
        return plan, False, "all in bed: night at {due}"
    if now >= plan["due"]:
        return dict(DONE), True, "night now, all in bed"
    return plan, False, None


def _late(plan, answer, now, times, settings, pick):
    if now >= times.latest:
        return dict(DONE), True, "night now, the latest time is reached"
    if answer == NOBODY:
        return dict(DONE), True, "night now, nobody is home"
    if not plan["waiting"]:
        if answer != UP:
            return dict(DONE), True, "night now, {}".format(
                "all in bed" if answer == IN_BED else "no answer about who is in bed")
        return {**EMPTY, "waiting": True}, False, "somebody is up: night waits, until {latest} at the latest"
    if answer is None:
        if plan["silent_since"] is None:
            plan["silent_since"] = now
        if now - plan["silent_since"] >= SILENCE_S:
            return dict(DONE), True, "night now, no answer about who is in bed"
        return plan, False, None
    plan["silent_since"] = None
    if answer == UP:
        why = None if plan["due"] is None else "cancelled: somebody got up"
        plan["due"] = None
        return plan, False, why
    if plan["due"] is None:
        plan["due"] = min(now + pick(settings.after_min_s, settings.after_max_s), times.latest)
        return plan, False, "all in bed: night at {due}"
    if now >= plan["due"]:
        return dict(DONE), True, "night now, all in bed"
    return plan, False, None


def scene_after_restart(calculated: str, plan: dict, now: float, times: Times,
                        last_scene, last_at, waiting_scene: str) -> str:
    """The clock alone is wrong twice: after an early night, and while night waits."""
    if calculated not in ("evening", "early_night", "night"):
        return calculated  # it is morning
    # Done and dark: somebody may have started it by hand before the earliest time.
    if last_scene == "night" and last_at is not None and last_at <= now and (last_at >= times.earliest or plan["done"]):
        return "night"
    if calculated == "night" and plan["waiting"] and now < times.latest:
        return waiting_scene
    return calculated


def clean_plan(raw, night: str) -> dict:
    """A saved plan, if it is whole and belongs to this night."""
    if not isinstance(raw, dict) or raw.get("night") != night or not all(
            isinstance(raw.get(k), bool) for k in ("waiting", "done")):
        return dict(EMPTY)
    numbers = {k: raw.get(k) for k in ("due", "silent_since")}
    if any(v is not None and (isinstance(v, bool) or not isinstance(v, (int, float))) for v in numbers.values()):
        return dict(EMPTY)
    return {"waiting": raw["waiting"], **numbers, "done": raw["done"]}
