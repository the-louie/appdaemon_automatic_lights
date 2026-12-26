"""
Automatic Lights - Home Assistant AppDaemon App
Copyright (c) 2025 the_louie
"""

from __future__ import annotations

import datetime
import json
import os
import random
import time
from dataclasses import asdict, dataclass, field

import appdaemon.plugins.hass.hassapi as hass

import bedtime_night
import irisone_bus
import message_gate
import notification_policy as policy
import state_intent

# Configuration defaults
DEFAULT_ELEVATION_THRESHOLD = 3.0
DEFAULT_MORNING_START = "05:30"
DEFAULT_LATE_MORNING_START = None
DEFAULT_EARLY_NIGHT_START = None
DEFAULT_NIGHT_START = "23:30"
DEFAULT_LIGHT_DELAY_MIN = 2
DEFAULT_LIGHT_DELAY_MAX = 5
DEFAULT_ROOM_DELAY_MIN = 30
DEFAULT_ROOM_DELAY_MAX = 120

# Entity constants
SUN_ENTITY = "sun.sun"
TIME_STATE_ENTITY = "irisone.time_state"
INTENT_HEARTBEAT_S = 3600  # H-78: republish the intent hourly

# State machine order for cumulative scene merging on init
STATE_ORDER = ("night", "morning", "late_morning", "day", "evening", "early_night")
# Evening is also reached straight from the morning states once the sun is falling and
# it is dark (H-81). On a dark day (2026-12-12, 2026-12-14) the light never passed the
# threshold while the sun was rising, so "day" never started, and evening, reachable
# only from day, never came either: late_morning ran until early_night at 21:19.
EVENING_FROM_STATES = ("morning", "late_morning", "day")

# T-79: the last scene this app applied, kept across restarts so a restart only
# replays the scenes it actually missed. Without it, every restart replayed the
# whole day and turned off lights people had switched on (office ceiling light,
# 2026-11-11 20:12). Older than this, the record says nothing about today and the
# full replay is used. The longest real scene is a midsummer "day" of ~17 h.
DEFAULT_SCENE_STATE_FILE = "/conf/automatic_lights_scene.json"
# The verified scene results, kept on disk so a restart or reload does not
# empty the daily report (H-83).
DEFAULT_AUDIT_HISTORY_FILE = "/conf/automatic_lights_audit.json"
# Tonight's decision when night follows bedtime, kept so a restart does not forget it.
DEFAULT_BEDTIME_FILE = "/conf/automatic_lights_bedtime.json"
# A look comes every minute, so a night that has not started this long after the latest time was missed.
BEDTIME_OVER_S = 300
SCENE_RECORD_MAX_AGE = 20 * 3600

# T-80: a staggered scene takes 9-15 minutes (measured 2026-11-21..30: 555-923 s,
# median 764 s, 39 scenes). The record also lists the commands not yet sent, so a
# restart inside that window finishes the scene instead of leaving those lights as
# they were until the next scene, hours later. The resume waits a minute: right
# after a Home Assistant restart the lights read "unavailable" until their
# integrations are up, and a command sent then is lost.
DEFAULT_RESUME_DELAY_SECONDS = 60.0


# The longest a scheduled scene comes before its configured time (_schedule_daily_events).
SCENE_MAX_EARLY = datetime.timedelta(minutes=45)
# The "room" of a lamp that has none in Home Assistant. No area id can look like this.
NO_ROOM = "(no room)"


def scenes_to_replay(last_scene, last_at, target, now, max_age=SCENE_RECORD_MAX_AGE):
    """The scenes a (re)starting app must apply to reach `target`.

    Scenes are deltas, so the answer is the run of scenes after the last one
    applied, up to and including `target`:
    - nothing recorded, record too old, or unknown names: the whole chain from
      night (the behaviour before T-79, right for a first start);
    - the same scene: nothing; the lights are as people left them;
    - an earlier scene today: the ones in between, e.g. evening -> early_night;
    - a later scene than target: midnight passed, so night through target.
    """
    full = list(STATE_ORDER[: STATE_ORDER.index(target) + 1]) \
        if target in STATE_ORDER else [target]
    if (last_scene not in STATE_ORDER or target not in STATE_ORDER
            or last_at is None or now - last_at > max_age):
        return full
    li, ti = STATE_ORDER.index(last_scene), STATE_ORDER.index(target)
    if li == ti:
        return []
    if li < ti:
        return list(STATE_ORDER[li + 1: ti + 1])
    return full


def unsent_to_resume(last_scene, last_at, target, now, unsent, replayed,
                     max_age=SCENE_RECORD_MAX_AGE):
    """T-80: which unsent commands of an interrupted scene to send after a restart.

    Only when the restart continues from the recorded scene (same scene, or a
    later one the same day). A full replay (no record, a stale one, or midnight
    passed) rebuilds the day and supersedes them. A light the replay just
    commanded is the replay's, not the old scene's.
    """
    if (last_scene not in STATE_ORDER or target not in STATE_ORDER
            or last_at is None or now - last_at > max_age
            or STATE_ORDER.index(last_scene) > STATE_ORDER.index(target)):
        return []
    return [u for u in unsent if u["entity"] not in replayed]


def came_early(calculated: str, last_scene: str | None, last_at: datetime.datetime | None,
               now: datetime.datetime) -> str | None:
    """The recorded scene when it is ahead of the clock, else None.

    The clock rules use the plain times, but morning, early night and night start up to
    45 minutes before them. Going by the clock alone, a restart in between would go back
    to the scene before and light the house just before midnight. In summer "day" can come
    before the morning's time too. `now` and `last_at` are aware datetimes. The night counts
    from noon to noon, for people also start it by hand.
    """
    if last_at is None or last_at > now:
        return None
    half_day = datetime.timedelta(hours=12)
    if last_scene == "night" and calculated in ("evening", "early_night"):
        return "night" if (last_at - half_day).date() == (now - half_day).date() else None
    if (last_scene, calculated) in (("morning", "night"), ("day", "night"), ("early_night", "evening"),
                                    ("early_night", "day")):
        return last_scene if now - last_at <= SCENE_MAX_EARLY else None
    return None


def resume_decision(before, current, target: bool) -> str:
    """What to do, after a restart, with one light the scene never got to.

    - "already": it is in the state the scene wanted; nothing to send.
    - "command": it is as it was when the scene started (or unreadable, where
      sending is what the stagger would have done), so send the command now.
    - "skip": it changed since the scene started and not to the scene's state,
      so a person (or another app) set it; T-79's rule is to leave it alone.
    """
    want = "on" if target else "off"
    if current is None or current in HA_UNAVAILABLE_STATES:
        return "command"
    if current == want:
        return "already"
    if current == before:
        return "command"
    return "skip"

# Verification: how long after the last staggered command to check the result,
# how many results to keep, and when to summarise the day.
DEFAULT_AUDIT_MARGIN_SECONDS = 30
DEFAULT_AUDIT_HISTORY = 200
# Just after midnight, for the day before (H-83): the night scene (23:45-23:50)
# is verified about 13 min later, so a 23:55 report never counted it.
DEFAULT_DAILY_REPORT_TIME = "00:10:00"

# Notification. The channel matters: a notification that names no channel goes
# to the companion app's default one, which on this household's phone is
# disabled -- Android discards it while Home Assistant reports success (T-52).
DEFAULT_NOTIFY_CHANNEL = "light_alerts"
DEFAULT_NOTIFY_PRIORITY = "high"

# Throttle / logging
SUN_HANDLER_THROTTLE_SECONDS = 60
NO_TRANSITION_LOG_INTERVAL = 15  # Log every Nth no-transition check (~15 min)

# HA states that indicate a sensor is not reporting valid data, and equally
# that a command sent to that entity will not turn anything on. `None` from
# get_state is handled separately: a missing entity is a config error, an
# unavailable one is usually a flat battery or a device off the network.
# The set itself is shared estate-wide since S7-07 (T-06): see ha_states.py.
from ha_states import HA_UNAVAILABLE_STATES


@dataclass
class SolarConfig:
    """Solar radiation sensor configuration."""

    sensor: str | None = None
    threshold: float | None = None
    elevation_threshold: float = DEFAULT_ELEVATION_THRESHOLD

    @property
    def is_enabled(self) -> bool:
        return self.sensor is not None and self.threshold is not None


@dataclass
class StaggerConfig:
    """Staggered light control timing configuration."""

    light_delay_min: float = DEFAULT_LIGHT_DELAY_MIN
    light_delay_max: float = DEFAULT_LIGHT_DELAY_MAX
    room_delay_min: float = DEFAULT_ROOM_DELAY_MIN
    room_delay_max: float = DEFAULT_ROOM_DELAY_MAX


@dataclass
class ExpectedAbsence:
    """An entity that is *supposed* to be unavailable, for a stated period.

    `switch.v2_kok_girlang` is a Christmas ornament. It is unplugged for eleven
    months of the year, so an alarm on it would fire from December to November
    and teach everyone to ignore the alarm -- which is worse than not having
    one. Suppressing it needs two things and neither is optional:

    `reason`  -- a suppression nobody can explain is a suppression nobody dares
                 remove, so it becomes permanent by default.
    `review`  -- past this date the entry stops suppressing and starts warning
                 about itself. That is the difference between a decision with an
                 expiry and a silence that outlives the person who set it.
    """

    entity_id: str
    reason: str
    review: datetime.date


@dataclass
class Divergence:
    """One entity that did not end up where the scene put it."""

    entity_id: str
    group: str
    expected: str
    actual: str


@dataclass
class AuditResult:
    """What a scene asked for, against what the house actually did.

    The reachability audit (U0xx) answers "could this command land". This
    answers the different and harder question: "did it". An entity can be
    perfectly reachable, accept the command, and still not be in the commanded
    state a minute later -- someone used the wall switch, a bulb dropped off
    and rejoined, a competing app wrote over it. Nothing in this system has
    ever looked.
    """

    scene: str
    when: str
    checked: int
    skipped: int
    diverged: list[Divergence]
    checked_ids: list[str] = field(default_factory=list)
    # When the scene was activated. The night scene starts ~23:48 and is
    # verified after midnight; the daily report counts it by this (H-83).
    started: str = ""

    @property
    def clean(self) -> bool:
        return not self.diverged

    @property
    def day_text(self) -> str:
        return (self.started or self.when)[:10]


@dataclass
class EntityControl:
    """A single entity to be controlled during a scene activation."""

    entity_id: str
    target_state: bool
    area: str
    group: str


class AutomaticLights(hass.Hass):
    """Automatic lighting control based on time and sun position."""

    publish_intent: bool = False  # H-78; set from config in _load_config()
    audit_history_file: str | None = None  # H-83; set in initialize()
    bedtime: bedtime_night.Settings | None = None  # night follows bedtime; off by default
    _bedtime_plan: tuple[str, dict] | None = None  # (night, plan)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_state: str = "night"
        self.groups: dict[str, list[str]] = {}
        self._last_throttle_time: float = 0.0
        self._no_transition_log_counter: int = 0
        self.area_list: list[str] = []
        self.area_entity_map: dict[str, list[str]] = {}
        self.entity_to_area: dict[str, str] = {}
        self.group_area_entities: dict[str, dict[str, list[str]]] = {}
        self.solar: SolarConfig = SolarConfig()
        self.stagger: StaggerConfig = StaggerConfig()
        self.morning_start: str = DEFAULT_MORNING_START
        self.late_morning_start: str | None = DEFAULT_LATE_MORNING_START
        self.early_night_start: str | None = DEFAULT_EARLY_NIGHT_START
        self.night_start: str = DEFAULT_NIGHT_START
        self.scenes: dict = {}
        self.expected_absent: dict[str, ExpectedAbsence] = {}
        self.audit_history: list[AuditResult] = []
        self.audit_margin: float = DEFAULT_AUDIT_MARGIN_SECONDS
        self.audit_history_limit: int = DEFAULT_AUDIT_HISTORY
        self.daily_report_time: str = DEFAULT_DAILY_REPORT_TIME
        self.notify_targets: list[str] = []
        self.notification_channel: str | None = DEFAULT_NOTIFY_CHANNEL
        self.notification_priority: str | None = DEFAULT_NOTIFY_PRIORITY
        self.quiet_start: int = policy.DEFAULT_QUIET_START
        self.quiet_end: int = policy.DEFAULT_QUIET_END
        self.repeat_after: float = policy.DEFAULT_REPEAT_AFTER
        self._notify_state: dict[str, float] = {}
        self._pending_timers: list = []
        self.scene_state_file: str = DEFAULT_SCENE_STATE_FILE
        # T-80: staggered commands not yet sent: entity, target, area, group and
        # the state the light had when the scene started ("before").
        self._pending: list[dict] = []
        self.resume_delay: float = DEFAULT_RESUME_DELAY_SECONDS
        # H-78: what the current scene expects, for the 3-hourly state check.
        self._intent: dict[str, str] = {}
        self._intent_since: datetime.datetime | None = None

    def initialize(self):
        """Initialize the app."""
        self.log("[A001] Starting initialization")
        # A-71.5: an older shared module winning AppDaemon's import path must stop
        # the app here, where the watchdog sees it, not at the first divergence.
        if not hasattr(policy, "should_notify") or not hasattr(irisone_bus, "presence_for_target"):
            raise RuntimeError("stale shared module on the import path: {}, {}".format(
                policy.__file__, irisone_bus.__file__))

        self._load_config()
        self._setup_groups_and_areas()
        self.scene_state_file = self.args.get("scene_state_file", DEFAULT_SCENE_STATE_FILE)
        self.current_state = self._state_after_restart(self._calculate_state())
        # H-67: publish at start too, or readers keep the pre-restart value
        # until the next transition (2026-12-02: late_morning until 21:18).
        self.set_state(TIME_STATE_ENTITY, state=self.current_state, replace=True)
        self._set_intent(self.current_state)
        if self.publish_intent:
            self.run_every(self._publish_intent, "now+{}".format(INTENT_HEARTBEAT_S),
                           INTENT_HEARTBEAT_S)

        self._register_listeners()
        self._schedule_daily_report()

        self._audit_lighting_groups("startup")
        self.audit_history_file = self.args.get(
            "audit_history_file", DEFAULT_AUDIT_HISTORY_FILE)
        self.audit_history = self._load_audit_history()
        self.resume_delay = self._positive_number(
            self.args.get("resume_delay_seconds"), DEFAULT_RESUME_DELAY_SECONDS,
            "resume_delay_seconds")
        last_scene, last_at = self._load_scene_record()
        unsent = self._load_unsent_commands()
        now = time.time()
        chain = scenes_to_replay(last_scene, last_at, self.current_state, now)
        replayed: set[str] = set()
        if chain:
            replayed = self._activate_cumulative_state(self.current_state, chain)
        else:
            self.log(
                "[F010] Restart in '{}', the scene last applied at {}: nothing missed, "
                "lights left as they are".format(
                    self.current_state,
                    time.strftime("%H:%M", time.localtime(last_at))))
        self._pending = unsent_to_resume(
            last_scene, last_at, self.current_state, now, unsent, replayed)
        self._save_scene_record(self.current_state)
        if self._pending:
            self.log(
                "[F013] Scene '{}' was interrupted with {} commands unsent ({}): "
                "resuming in {:.0f}s".format(
                    last_scene, len(self._pending),
                    ", ".join(u["entity"] for u in self._pending), self.resume_delay))
            self._pending_timers.append(self.run_in(self._resume_unsent, self.resume_delay))

        # Last: a random time that has just passed fires at once, on top of the start.
        self._schedule_daily_events()
        self.log("[A003] Initialization complete: state={}".format(self.current_state))

    # ── Configuration ──────────────────────────────────────────────

    def _parse_time_config(self, key: str, default: str | None) -> str | None:
        """Read and validate a time configuration value."""
        raw = self.args.get(key, default)
        if raw is None:
            return None
        try:
            self.parse_time(raw)
            return raw
        except (ValueError, TypeError):
            self.log(
                "[A011] WARNING: Invalid time '{}' for '{}', "
                "using default '{}'".format(raw, key, default)
            )
            return default

    def _load_config(self):
        """Load and validate all configuration from apps.yaml."""
        publish = self.args.get("publish_intent", False)
        if not isinstance(publish, bool):
            raise ValueError("publish_intent must be true or false, got {!r}".format(publish))
        self.publish_intent = publish
        self.morning_start = self._parse_time_config(
            "morning_start", DEFAULT_MORNING_START
        )
        self.late_morning_start = self._parse_time_config(
            "late_morning_start", DEFAULT_LATE_MORNING_START
        )
        self.early_night_start = self._parse_time_config(
            "early_night_start", DEFAULT_EARLY_NIGHT_START
        )
        self.night_start = self._parse_time_config(
            "night_start", DEFAULT_NIGHT_START
        )
        self.bedtime = bedtime_night.read_settings(
            self.args.get("bedtime_night"), self.parse_time(self.night_start), self.parse_time)
        self.bedtime_file = self.args.get("bedtime_state_file", DEFAULT_BEDTIME_FILE)
        self.scenes = self.args.get("scenes", {})
        self.expected_absent = self._load_expected_absent()

        audit_raw = self.args.get("audit") or {}
        self.audit_margin = self._positive_number(
            audit_raw.get("verify_margin_seconds"), DEFAULT_AUDIT_MARGIN_SECONDS,
            "audit.verify_margin_seconds",
        )
        self.audit_history_limit = int(
            self._positive_number(
                audit_raw.get("history"), DEFAULT_AUDIT_HISTORY, "audit.history"
            )
        )
        self.daily_report_time = self._parse_time_config(
            "audit_daily_report_time", DEFAULT_DAILY_REPORT_TIME
        )
        self._load_notify_config()

        # Solar radiation
        solar_raw = self.args.get("solar_radiation", {})
        sensor = solar_raw.get("sensor")
        threshold = solar_raw.get("threshold")
        elevation_threshold = solar_raw.get(
            "elevation_threshold", DEFAULT_ELEVATION_THRESHOLD
        )

        if threshold is not None:
            try:
                threshold = float(threshold)
            except (ValueError, TypeError):
                self.log(
                    "[A004] WARNING: Invalid solar threshold '{}', "
                    "disabling solar radiation".format(threshold)
                )
                sensor = None
                threshold = None

        try:
            elev_thresh = float(elevation_threshold)
        except (ValueError, TypeError):
            self.log(
                "[A012] WARNING: Invalid elevation_threshold '{}', "
                "using default {}".format(
                    elevation_threshold, DEFAULT_ELEVATION_THRESHOLD
                )
            )
            elev_thresh = DEFAULT_ELEVATION_THRESHOLD

        self.solar = SolarConfig(
            sensor=sensor,
            threshold=threshold,
            elevation_threshold=elev_thresh,
        )

        # Staggering
        stagger_raw = self.args.get("staggering", {})
        self.stagger = StaggerConfig(
            light_delay_min=stagger_raw.get("light_delay_min", DEFAULT_LIGHT_DELAY_MIN),
            light_delay_max=stagger_raw.get("light_delay_max", DEFAULT_LIGHT_DELAY_MAX),
            room_delay_min=stagger_raw.get("room_delay_min", DEFAULT_ROOM_DELAY_MIN),
            room_delay_max=stagger_raw.get("room_delay_max", DEFAULT_ROOM_DELAY_MAX),
        )

        self.log(
            "[A002] Configuration loaded: morning={}, late_morning={}, "
            "early_night={}, night={}, solar={}, "
            "stagger=light {}-{}s, area {}-{}s".format(
                self.morning_start,
                self.late_morning_start or "disabled",
                self.early_night_start or "disabled",
                self.night_start,
                "enabled" if self.solar.is_enabled else "disabled",
                self.stagger.light_delay_min,
                self.stagger.light_delay_max,
                self.stagger.room_delay_min,
                self.stagger.room_delay_max,
            )
        )

    def _register_listeners(self):
        """Register state and event listeners."""
        # Validate sun entity is available before registering
        elevation = self.get_state(SUN_ENTITY, attribute="elevation")
        rising = self.get_state(SUN_ENTITY, attribute="rising")
        if elevation is not None and str(elevation) not in HA_UNAVAILABLE_STATES:
            self.log(
                "[A007] Sun entity '{}' elevation={}, rising={}".format(
                    SUN_ENTITY, elevation, rising
                )
            )
        else:
            self.log(
                "[A008] WARNING: Sun entity '{}' unavailable (elevation='{}') "
                "— day/evening auto-transitions will not work".format(
                    SUN_ENTITY, elevation
                ),
                level="WARNING",
            )

        self.listen_state(
            self._handle_sun_pos, SUN_ENTITY, attribute="elevation"
        )
        self.listen_event(
            self._handle_manual_scene, event="call_service", domain="scene"
        )

    def _schedule_daily_report(self):
        """One summary a day, so a quiet day is visibly quiet rather than absent."""
        if not self.daily_report_time:
            return
        try:
            self.run_daily(self._daily_light_report, self.daily_report_time)
            self.log(
                "[V007] Daily light report scheduled for {}".format(
                    self.daily_report_time
                )
            )
        except Exception as exc:
            if isinstance(exc, (TypeError, AttributeError, NameError)):
                raise
            self.log(
                "[V008] Could not schedule the daily light report: {}".format(exc),
                level="ERROR",
            )

    def _schedule_daily_events(self):
        """Schedule daily time-based transitions."""
        self.run_daily(
            self._on_morning_schedule,
            self.morning_start,
            random_start=-45 * 60,
            random_end=-30 * 60,
        )
        self.log(
            "[A005] Scheduled morning at {} (random window -45 to -30 min)".format(
                self.morning_start
            )
        )

        if self.late_morning_start:
            self.run_daily(
                self._on_late_morning_schedule,
                self.late_morning_start,
            )
            self.log(
                "[A009] Scheduled late_morning at {}".format(
                    self.late_morning_start
                )
            )

        if self.early_night_start:
            self.run_daily(
                self._on_early_night_schedule,
                self.early_night_start,
                random_start=-15 * 60,
                random_end=-10 * 60,
            )
            self.log(
                "[A010] Scheduled early_night at {} (random window -15 to -10 min)".format(
                    self.early_night_start
                )
            )

        self.run_daily(
            self._on_night_schedule,
            self.night_start,
            random_start=-15 * 60,
            random_end=-10 * 60,
        )
        self.log(
            "[A006] Scheduled night at {} (random window -15 to -10 min)".format(
                self.night_start
            )
        )

        if self.bedtime:
            self.run_every(self._look_at_bedtime, "now+60", 60)
            self.log("[C001] Night follows bedtime ({}): from {}, at the latest {}, on New Year's Eve {}".format(
                self.bedtime.entity, self.bedtime.earliest, self.bedtime.latest,
                self.bedtime.latest_new_years_eve))

    # ── Group and area setup ───────────────────────────────────────

    def _today(self) -> datetime.date:
        """Today, on AppDaemon's clock rather than the process's.

        No fallback to datetime.now(): that is the container's timezone, not
        Home Assistant's, and if get_now() is unavailable the app has a bigger
        problem than a date. Tests override this method.
        """
        return self.get_now().date()

    def _positive_number(self, value, default: float, key: str) -> float:
        """A knob that must be a positive number, or the default, loudly."""
        if value is None:
            return default
        try:
            number = float(value)
        except (ValueError, TypeError):
            number = None
        if number is None or number <= 0:
            self.log(
                "[A013] {} must be a positive number, got {!r} -- using "
                "{}".format(key, value, default),
                level="WARNING",
            )
            return default
        return number

    def _load_expected_absent(self) -> dict[str, ExpectedAbsence]:
        """Parse `expected_absent`, rejecting entries loudly rather than silently.

        Per D1 (fail loud), a malformed entry is dropped and reported. Dropping
        it means the entity goes back to warning normally, which is the safe
        direction: a broken suppression should make noise, not silence.
        """
        raw = self.args.get("expected_absent") or {}
        if not isinstance(raw, dict):
            self.log(
                "[U012] expected_absent must be a mapping of entity_id to "
                "{{reason, review}}, got {} -- ignoring all of it".format(
                    type(raw).__name__
                ),
                level="ERROR",
            )
            return {}

        parsed: dict[str, ExpectedAbsence] = {}
        for entity_id, spec in raw.items():
            if not isinstance(spec, dict):
                self.log(
                    "[U012] expected_absent['{}'] must be a mapping with "
                    "reason and review, got {} -- entry ignored".format(
                        entity_id, type(spec).__name__
                    ),
                    level="ERROR",
                )
                continue

            reason = str(spec.get("reason") or "").strip()
            if not reason:
                self.log(
                    "[U012] expected_absent['{}'] has no reason -- entry "
                    "ignored. A suppression nobody can explain is one nobody "
                    "dares remove.".format(entity_id),
                    level="ERROR",
                )
                continue

            review_raw = spec.get("review")
            if review_raw is None:
                self.log(
                    "[U012] expected_absent['{}'] has no review date -- entry "
                    "ignored. Without one the suppression is permanent.".format(
                        entity_id
                    ),
                    level="ERROR",
                )
                continue

            review = self._parse_review_date(entity_id, review_raw)
            if review is None:
                continue

            parsed[entity_id] = ExpectedAbsence(entity_id, reason, review)

        if parsed:
            self.log(
                "[U013] {} expected-absent entrie(s): {}".format(
                    len(parsed),
                    ", ".join(
                        "{} until {}".format(e.entity_id, e.review)
                        for e in parsed.values()
                    ),
                )
            )
        return parsed

    def _parse_review_date(self, entity_id: str, value) -> datetime.date | None:
        """Accept a real date from YAML, or an ISO string. Reject anything else."""
        if isinstance(value, datetime.datetime):
            return value.date()
        if isinstance(value, datetime.date):
            return value
        try:
            return datetime.date.fromisoformat(str(value).strip())
        except (ValueError, TypeError):
            self.log(
                "[U012] expected_absent['{}'] review '{}' is not a YYYY-MM-DD "
                "date -- entry ignored".format(entity_id, value),
                level="ERROR",
            )
            return None

    def _absence_verdict(self, entity_id: str) -> tuple[str, ExpectedAbsence | None]:
        """Classify an unreachable entity: 'unexpected', 'expected', 'expired'."""
        entry = self.expected_absent.get(entity_id)
        if entry is None:
            return "unexpected", None
        if self._today() > entry.review:
            return "expired", entry
        return "expected", entry

    # ── Telling someone ────────────────────────────────────────────

    def _load_notify_config(self):
        """Notification is opt-in, and its absence is stated rather than assumed.

        The watchdog *raises* without `notify_targets`, because a watchdog that
        cannot tell anyone is pointless. This app is different: it controlled
        lights correctly for a long time before it could notify anything, and
        making the key mandatory would stop every light in the house on the
        next pull. So it is optional -- but silence about being unable to speak
        is exactly the failure this whole sprint is about, so it says so once,
        at startup, at WARNING.
        """
        raw = self.args.get("notify_targets") or []
        if isinstance(raw, str):
            raw = [raw]

        targets: list[str] = []
        if not isinstance(raw, list):
            self.log(
                "[N001] notify_targets must be a list of service names, got "
                "{} -- divergences will be logged but not sent".format(
                    type(raw).__name__
                ),
                level="ERROR",
            )
        else:
            for target in raw:
                if not isinstance(target, str) or not target.strip():
                    self.log(
                        "[N001] notify_targets entries must be non-empty "
                        "strings, got {!r} -- skipped".format(target),
                        level="ERROR",
                    )
                    continue
                name = target.strip()
                if name.startswith("notify."):
                    # A whole sprint was lost to this shape once. Correct it and
                    # say so rather than sending to a service that cannot exist.
                    self.log(
                        "[N001] notify_targets takes the service name without "
                        "the domain: using {!r}, not {!r}".format(
                            name[len("notify."):], name
                        ),
                        level="WARNING",
                    )
                    name = name[len("notify."):]
                targets.append(name)

        self.notify_targets = targets
        if not targets:
            self.log(
                "[N002] No notify_targets configured -- light divergences will "
                "be logged only. Nobody will be told.",
                level="WARNING",
            )

        channel = self.args.get("notification_channel", DEFAULT_NOTIFY_CHANNEL)
        self.notification_channel = channel if isinstance(channel, str) else None
        if channel is not None and not isinstance(channel, str):
            self.log(
                "[N001] notification_channel must be a string, got {!r} -- "
                "sending without one, which Android may discard".format(channel),
                level="ERROR",
            )
        priority = self.args.get("notification_priority", DEFAULT_NOTIFY_PRIORITY)
        self.notification_priority = priority if isinstance(priority, str) else None

        self.quiet_start = int(
            self._hour_config("quiet_start", policy.DEFAULT_QUIET_START)
        )
        self.quiet_end = int(
            self._hour_config("quiet_end", policy.DEFAULT_QUIET_END)
        )
        self.repeat_after = self._positive_number(
            self.args.get("repeat_after"), policy.DEFAULT_REPEAT_AFTER, "repeat_after"
        )

    def _hour_config(self, key: str, default: int) -> int:
        value = self.args.get(key, default)
        try:
            hour = int(value)
        except (ValueError, TypeError):
            hour = None
        if hour is None or not 0 <= hour <= 23:
            self.log(
                "[N001] {} must be an hour 0-23, got {!r} -- using {}".format(
                    key, value, default
                ),
                level="WARNING",
            )
            return default
        return hour

    def _notification_data(self) -> dict:
        """Companion-app data block. See T-52, and do not drop it.

        A notification that does not name a channel goes to the companion app's
        default channel, which on this household's phone is disabled. Android
        discards it and Home Assistant reports success -- the exact shape of
        failure this sprint exists to remove.
        """
        if not self.notification_channel:
            return {}
        data = {"channel": self.notification_channel}
        if self.notification_priority:
            data["priority"] = self.notification_priority
            data["ttl"] = 0
        return data

    def _notify_divergences(self, result: AuditResult) -> list[str]:
        """Tell someone, once per light per repeat window.

        Keyed per entity rather than per scene, so a single stuck light does
        not produce a message at every transition all day -- and so a second
        light going wrong is still news even while the first is being held.
        """
        # A light that was reported and is now fine must have its state
        # cleared, or its NEXT failure is held as a repeat and nobody is told.
        # policy.apply drops keys absent from the active set for exactly this
        # reason, but it only sees the entities of one scene, so the clearing
        # has to be scoped to what this run actually checked.
        healthy = set(result.checked_ids) - {d.entity_id for d in result.diverged}
        for entity_id in healthy:
            if self._notify_state.pop(entity_id, None) is not None:
                self.log(
                    "[N006] {} is back in the commanded state; its next failure "
                    "will be reported as news".format(entity_id)
                )

        if result.clean or not self.notify_targets:
            return []

        keys = {d.entity_id for d in result.diverged}
        now_epoch = self._now_epoch()
        to_send, held, new_state = policy.apply(
            keys,
            now_epoch,
            self._now_hour(),
            self._notify_state,
            quiet_start=self.quiet_start,
            quiet_end=self.quiet_end,
            repeat_after=self.repeat_after,
        )
        before, self._notify_state = self._notify_state, new_state

        if held:
            self.log(
                "[N005] Holding {} light divergence(s): {}".format(
                    len(held),
                    ", ".join("{} ({})".format(k, why) for k, why in held),
                )
            )
        if not to_send:
            return []

        sending = {k for k, _ in to_send}
        lines = [
            "{} wanted {} but is {}".format(d.entity_id, d.expected, d.actual)
            for d in result.diverged
            if d.entity_id in sending
        ]
        body = "Scene '{}':\n{}".format(result.scene, "\n".join(lines))

        # URGENT (owner, IQ-18 2026-10-29): the household lives with a light that
        # did not obey. The gate never drops it; it is called so the class is
        # stated (IQ-12) and counted (IQ-28). Never dropping is also why apply()'s
        # mark above needs no uncommit here.
        domain = self.get_state(irisone_bus.DOMAIN)
        sent, reached = [], False
        for target in self.notify_targets:
            in_home, _ = irisone_bus.presence_for_target(domain, target, now_epoch)
            _, gate_reason = policy.should_notify(policy.URGENT, in_home)
            self._report_gate(",".join(sorted(sending)), target, gate_reason)
            try:
                outcome, _ = message_gate.deliver(
                    self, message_gate.NOW, "Lampor", ",".join(sorted(sending)), target, body,
                    lambda t=target: self.call_service(
                        "notify/{}".format(t),
                        title="Lights did not do as told",
                        message=body,
                        data=self._notification_data(),
                    ))
                if outcome == message_gate.OUT_FAILED:
                    self.log("[N004] Home Assistant did not take the message to {}".format(target), level="WARNING")
                    continue
                reached = True
                if outcome != message_gate.OUT_KEPT:
                    sent.append(target)
            except Exception as exc:
                if isinstance(exc, (TypeError, AttributeError, NameError)):
                    raise
                # One bad target must not stop the others being told.
                self.log(
                    "[N004] Could not notify {}: {}".format(target, exc),
                    level="ERROR",
                )
        if not reached:  # nobody was told: the next audit tries again, not the one after repeat_after
            for key in sending:
                self._notify_state = policy.uncommit(self._notify_state, before, key)
        self.log(
            "[N003] Notified {} about {} light divergence(s)".format(
                ", ".join(sent) or "nobody", len(sending)
            )
        )
        return sent

    def _report_gate(self, key: str, target: str, reason: str) -> None:
        """Count the decision in irisone.notify_gate_stats (IQ-28). Never blocks a send."""
        try:
            self.fire_event(irisone_bus.GATE_EVENT, **irisone_bus.gate_event(
                self.name, key, target, policy.URGENT, True, reason))
        except Exception as exc:  # the counter is evidence, not a dependency
            if isinstance(exc, (TypeError, AttributeError, NameError)):
                raise
            self.log("[N007] Could not report gate decision: {}".format(exc), level="WARNING")

    def _now_epoch(self) -> float:
        """Epoch seconds. Note .timestamp(), not datetime subtraction: two
        datetimes sharing a tzinfo subtract to WALL-CLOCK difference, which is
        an hour wrong across the 25 October fold."""
        return self.get_now().timestamp()

    def _now_hour(self) -> int:
        return self.get_now().hour

    # ── Did it actually happen ─────────────────────────────────────

    def _expected_text(self, target_state: bool) -> str:
        return "on" if target_state else "off"

    def _verify_scene(self, kwargs):
        """Compare what a scene commanded against what the house did.

        Runs once per scene activation, after the staggered commands have had
        time to land. Unreachable entities are NOT reported here -- the U0xx
        audit already owns those, and repeating them would bury the finding
        this check exists for: an entity that IS reachable, DID accept the
        command, and is still in the wrong state.
        """
        scene_name = kwargs.get("scene")
        expectations = kwargs.get("expectations") or []
        started = kwargs.get("started") or ""

        diverged: list[Divergence] = []
        checked_ids: list[str] = []
        skipped = 0

        for entity_id, group, target in expectations:
            reachable, actual = self._entity_reachability(entity_id)
            if not reachable:
                skipped += 1
                continue
            verdict, _entry = self._absence_verdict(entity_id)
            if verdict == "expected":
                skipped += 1
                continue

            checked_ids.append(entity_id)
            want = self._expected_text(target)
            if actual != want:
                diverged.append(Divergence(entity_id, group, want, actual))

        result = AuditResult(
            scene=scene_name,
            when=self._now_text(),
            checked=len(checked_ids),
            skipped=skipped,
            diverged=diverged,
            checked_ids=checked_ids,
            started=started,
        )
        self._record_audit(result)

        if result.clean:
            self.log(
                "[V001] Scene '{}' verified: {} entities in the commanded "
                "state ({} skipped)".format(scene_name, len(checked_ids), skipped)
            )
        else:
            self.log(
                "[V002] Scene '{}' DIVERGED: {} of {} entities not in the "
                "commanded state -- {}".format(
                    scene_name,
                    len(diverged),
                    len(checked_ids),
                    ", ".join(
                        "{} ({}) wanted {} but is {}".format(
                            d.entity_id, d.group, d.expected, d.actual
                        )
                        for d in diverged
                    ),
                ),
                level="WARNING",
            )
        self._notify_divergences(result)
        return result

    def _record_audit(self, result: AuditResult):
        """Keep a bounded history so the daily report has something to read."""
        self.audit_history.append(result)
        if len(self.audit_history) > self.audit_history_limit:
            del self.audit_history[: -self.audit_history_limit]
        self._save_audit_history()

    def _load_audit_history(self) -> list[AuditResult]:
        """The results saved before a restart or reload (H-83); [] if none."""
        if not self.audit_history_file:
            return []
        try:
            with open(self.audit_history_file) as handle:
                raw = json.load(handle)
            history = [
                AuditResult(
                    scene=str(r["scene"]), when=str(r["when"]),
                    checked=int(r["checked"]), skipped=int(r["skipped"]),
                    diverged=[Divergence(**d) for d in r.get("diverged", [])],
                    checked_ids=list(r.get("checked_ids", [])),
                    started=str(r.get("started", "")),
                )
                for r in raw
            ]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError) as exc:
            self.log("[V009] Audit history unreadable ({}); starting empty".format(exc),
                     level="WARNING")
            return []
        return history[-self.audit_history_limit:]

    def _save_audit_history(self) -> None:
        """A failed write only costs the report the results before a restart."""
        if not self.audit_history_file:
            return
        tmp = "{}.tmp".format(self.audit_history_file)
        try:
            with open(tmp, "w") as handle:
                json.dump([asdict(r) for r in self.audit_history], handle)
            os.replace(tmp, self.audit_history_file)
        except OSError as exc:
            self.log("[V010] Could not save the audit history ({})".format(exc),
                     level="WARNING")

    def _now_text(self) -> str:
        return self.get_now().isoformat(timespec="seconds")

    def _schedule_verification(
        self, scene_name: str, entities: list[EntityControl], after: float
    ):
        """Check the result once the last staggered command has had time."""
        if not entities:
            return
        delay = max(0.0, after) + self.audit_margin
        expectations = [(e.entity_id, e.group, e.target_state) for e in entities]
        self.log(
            "[V003] Scene '{}': verifying {} entities in {:.0f}s".format(
                scene_name, len(expectations), delay
            )
        )
        handle = self.run_in(
            self._verify_scene, delay, scene=scene_name, expectations=expectations,
            started=self._now_text(),
        )
        self._pending_timers.append(handle)

    def _daily_light_report(self, kwargs=None) -> dict:
        """Summarise the day: how many transitions, how many diverged, and where.

        This is the artefact O1 has never had. "The lights behave as expected"
        stops being an opinion the moment there is a day of transitions with a
        pass or fail against each one.
        """
        # Run before noon, it reports the day before (the default runs at 00:10,
        # after the night scene's verification, H-83).
        day = self._today()
        if int(self._now_text()[11:13]) < 12:
            day -= datetime.timedelta(days=1)
        today = str(day)
        todays = [r for r in self.audit_history if r.day_text == today]

        if not todays:
            self.log(
                "[V004] Daily light report {}: no scene transitions recorded"
                .format(today),
                level="WARNING",
            )
            return {"date": today, "transitions": 0, "diverged": 0, "offenders": {}}

        bad = [r for r in todays if not r.clean]
        offenders: dict[str, int] = {}
        for result in bad:
            for d in result.diverged:
                offenders[d.entity_id] = offenders.get(d.entity_id, 0) + 1

        summary = {
            "date": today,
            "transitions": len(todays),
            "diverged": len(bad),
            "offenders": offenders,
            "skipped": sum(r.skipped for r in todays),
        }

        if not bad and summary["skipped"]:
            # Not "clean": a light that was not checked proves nothing. 2026-12-16..22
            # read "all verified clean" while a dead light was skipped in every scene.
            self.log(
                "[V005] Daily light report {}: {} transitions, every light that could "
                "be checked is right; {} light checks skipped (unreachable or "
                "expected absent)".format(today, len(todays), summary["skipped"])
            )
            return summary

        if not bad:
            self.log(
                "[V005] Daily light report {}: {} transitions, all verified "
                "clean".format(today, len(todays))
            )
            return summary

        self.log(
            "[V006] Daily light report {}: {} of {} transitions diverged. "
            "Worst offenders: {}".format(
                today,
                len(bad),
                len(todays),
                ", ".join(
                    "{} x{}".format(e, n)
                    for e, n in sorted(
                        offenders.items(), key=lambda kv: -kv[1]
                    )[:5]
                ),
            ),
            level="WARNING",
        )
        return summary

    def _entity_reachability(self, entity_id: str) -> tuple[bool, str]:
        """Return (reachable, why). `why` is the state, or 'missing'."""
        state = self.get_state(entity_id)
        if state is None:
            return False, "missing"
        text = str(state).lower()
        if text in HA_UNAVAILABLE_STATES:
            return False, text
        return True, text

    def _unreachable_members(self, group_id: str) -> list[tuple[str, str]]:
        """Members of `group_id` that would not respond to a command."""
        broken = []
        for entity_id in self.groups.get(group_id, []):
            reachable, why = self._entity_reachability(entity_id)
            if not reachable:
                broken.append((entity_id, why))
        return broken

    def _scenes_using(self, group_name: str) -> list[str]:
        """Scene names referencing this group, so a warning can name them."""
        return sorted(
            name for name, config in self.scenes.items() if group_name in config
        )

    def _configured_group_names(self) -> list[str]:
        """Group names any scene refers to, deduplicated, in first-seen order."""
        seen: dict[str, None] = {}
        for config in self.scenes.values():
            for group_name in config:
                seen.setdefault(group_name, None)
        return list(seen)

    def _audit_lighting_groups(self, context: str) -> int:
        """Warn about every group member that cannot respond to a command.

        Why this exists. On 2026-09-03 `group.bedroom_lightning` had exactly one
        member and that member was unavailable, so the late_morning, early_night
        and evening scenes had all been commanding a group that could not
        respond. The app logged "[H001] Turned ON" every time and nothing said
        otherwise. The group's own state read `unknown` rather than `off`.

        Returns the number of unreachable members, so callers and tests can
        assert on a number rather than on log text.
        """
        self.log("[U001] Reachability audit ({})".format(context))
        total = 0

        for group_name in self._configured_group_names():
            group_id = "group.{}".format(group_name)
            members = self.groups.get(group_id, [])
            scenes = self._scenes_using(group_name) or ["none"]

            if not members:
                self.log(
                    "[U004] Group '{}' has no members but is referenced by "
                    "scene(s) {} -- those scenes control nothing".format(
                        group_name, ", ".join(scenes)
                    ),
                    level="WARNING",
                )
                continue

            broken = self._unreachable_members(group_id)
            broken_ids = {e for e, _ in broken}

            # An entity that is reachable but still on the expected-absent list
            # has come back. Say so, or the entry outlives its own reason.
            for entity_id in members:
                if entity_id in self.expected_absent and entity_id not in broken_ids:
                    self.log(
                        "[U011] {} is reachable again but is still listed as "
                        "expected-absent ({}) -- remove the entry".format(
                            entity_id, self.expected_absent[entity_id].reason
                        )
                    )

            if not broken:
                continue

            # Split by verdict before deciding severity. A group that is dark on
            # purpose is not the same event as one that is dark by accident.
            unexpected: list[tuple[str, str]] = []
            for entity_id, why in broken:
                verdict, entry = self._absence_verdict(entity_id)
                if verdict == "expected":
                    self.log(
                        "[U009] Group '{}': {} is {}, expected until {} ({})".format(
                            group_name, entity_id, why, entry.review, entry.reason
                        )
                    )
                elif verdict == "expired":
                    self.log(
                        "[U010] Group '{}': {} is {} and its expected-absent "
                        "entry expired on {} ({}) -- confirm it is still "
                        "expected, or fix the device".format(
                            group_name, entity_id, why, entry.review, entry.reason
                        ),
                        level="WARNING",
                    )
                    unexpected.append((entity_id, why))
                else:
                    unexpected.append((entity_id, why))

            total += len(unexpected)
            if not unexpected:
                continue

            # A group where every member is down is a different problem from
            # one bad bulb: the scene has no effect at all. That is exactly what
            # went unnoticed with bedroom_lightning, so it gets its own level.
            if len(broken) == len(members):
                self.log(
                    "[U003] Group '{}' is ENTIRELY unreachable ({}/{}): {} -- "
                    "scene(s) {} command nothing".format(
                        group_name,
                        len(broken),
                        len(members),
                        ", ".join("{} is {}".format(e, w) for e, w in broken),
                        ", ".join(scenes),
                    ),
                    level="ERROR",
                )
                continue

            for entity_id, why in unexpected:
                self.log(
                    "[U002] Group '{}': {} is {} -- wanted by scene(s) {}".format(
                        group_name, entity_id, why, ", ".join(scenes)
                    ),
                    level="WARNING",
                )

        if total == 0:
            self.log("[U005] Reachability audit clean ({})".format(context))
        return total

    def _audit_scene_entities(
        self, scene_name: str, entities: list[EntityControl]
    ) -> int:
        """Warn about the entities this scene is about to fail to control."""
        broken = []
        for control in entities:
            reachable, why = self._entity_reachability(control.entity_id)
            if reachable:
                continue
            verdict, _entry = self._absence_verdict(control.entity_id)
            if verdict == "expected":
                continue  # dark on purpose; the startup audit records it
            broken.append((control, why))

        if not broken:
            return 0

        if len(broken) == len(entities):
            self.log(
                "[U006] Scene '{}' will control NOTHING: all {} entities are "
                "unreachable ({})".format(
                    scene_name,
                    len(entities),
                    ", ".join(
                        "{} is {}".format(c.entity_id, w) for c, w in broken
                    ),
                ),
                level="ERROR",
            )
            return len(broken)

        self.log(
            "[U007] Scene '{}': {} of {} entities unreachable -- {}".format(
                scene_name,
                len(broken),
                len(entities),
                ", ".join(
                    "{} ({}) is {}".format(c.entity_id, c.group, w)
                    for c, w in broken
                ),
            ),
            level="WARNING",
        )
        return len(broken)

    def _setup_groups_and_areas(self):
        """Setup groups and area mapping."""
        self.log("[B001] Starting groups and areas setup")

        self._load_groups()
        configured_entities = self._collect_configured_entities()

        self.log(
            "[B004] Found {} entities in configured groups".format(
                len(configured_entities)
            )
        )

        self._build_area_mappings(configured_entities)
        self._log_group_area_entity_mapping()

    def _load_groups(self):
        """Load all HA groups into self.groups."""
        state_groups = self.get_state("group")
        if not isinstance(state_groups, dict):
            self.log("[B003] WARNING: No groups found or invalid format")
            return

        for group_id, group_data in state_groups.items():
            entities = group_data.get("attributes", {}).get("entity_id", [])
            if isinstance(entities, list):
                self.groups[group_id] = entities
                self.log(
                    "[B002] Group {}: {} entities".format(group_id, len(entities))
                )

    def _collect_configured_entities(self) -> set[str]:
        """Collect all entity IDs referenced by configured scenes."""
        configured: set[str] = set()
        for scene_config in self.scenes.values():
            for group_name in scene_config:
                group_entity_id = f"group.{group_name}"
                if group_entity_id in self.groups:
                    configured.update(self.groups[group_entity_id])
        return configured

    def _build_area_mappings(self, configured_entities: set[str]):
        """Build area-to-entity and group-area-entity lookup tables."""
        self.log("[B005] Fetching areas from Home Assistant")
        self.area_list = self.areas()
        self.log("[B006] Found {} areas: {}".format(len(self.area_list), self.area_list))

        # Initialise group-area-entities lookup for configured groups
        for scene_config in self.scenes.values():
            for group_name in scene_config:
                group_entity_id = f"group.{group_name}"
                if group_entity_id in self.groups:
                    self.group_area_entities.setdefault(group_entity_id, {})

        # Precompute group entity sets for O(1) membership tests
        group_sets: dict[str, set[str]] = {
            gid: set(entities)
            for gid, entities in self.groups.items()
            if gid in self.group_area_entities
        }

        for area in self.area_list:
            all_area_entities = self.area_entities(area)
            if not all_area_entities:
                self.log("[B008] Area '{}': No entities found".format(area))
                continue

            filtered = [e for e in all_area_entities if e in configured_entities]
            self.area_entity_map[area] = filtered

            for entity in filtered:
                self.entity_to_area[entity] = area

            for group_id, group_set in group_sets.items():
                in_area = [e for e in filtered if e in group_set]
                if in_area:
                    self.group_area_entities[group_id][area] = in_area

            self.log(
                "[B007] Area '{}': {} configured of {} total entities".format(
                    area, len(filtered), len(all_area_entities)
                )
            )

        # The scenes go room by room, so a lamp without one needs a room of its own to be lit.
        roomless = sorted(configured_entities - self.entity_to_area.keys())
        for group_id, group_set in group_sets.items():
            without = [e for e in roomless if e in group_set]
            if without:
                self.group_area_entities[group_id][NO_ROOM] = without
        if roomless:
            self.log("[B018] No room in Home Assistant, driven anyway: {}".format(", ".join(roomless)), level="WARNING")

        for group_id, area_entities in self.group_area_entities.items():
            total = sum(len(e) for e in area_entities.values())
            self.log(
                "[B010] Group {}: {} entities across {} areas".format(
                    group_id, total, len(area_entities)
                )
            )

        self.log(
            "[B009] Areas setup complete: {} areas with entities, {} entities cached".format(
                len(self.area_entity_map), len(self.entity_to_area)
            )
        )

    def _log_group_area_entity_mapping(self):
        """Log all entities in configured groups, grouped by area."""
        self.log("[B011] === GROUP-AREA-ENTITY MAPPING ===")

        configured_groups: set[str] = set()
        for scene_config in self.scenes.values():
            for group_name in scene_config:
                configured_groups.add(f"group.{group_name}")

        for group_entity_id in sorted(configured_groups):
            group_name = group_entity_id.removeprefix("group.")

            if group_entity_id not in self.group_area_entities:
                self.log(
                    "[B016] {}: Group not found or has no entities".format(group_name)
                )
                continue

            self.log("[B012] {}:".format(group_name))
            area_entities = self.group_area_entities[group_entity_id]

            if not area_entities:
                self.log("[B015]   No entities found in any area")
                continue

            for area_id in sorted(area_entities):
                area_name = NO_ROOM if area_id == NO_ROOM else self.area_name(area_id)
                self.log("[B013]   {}:".format(area_name))
                for entity in sorted(area_entities[area_id]):
                    self.log("[B014]     - {}".format(entity))

        self.log("[B017] === END GROUP-AREA-ENTITY MAPPING ===")

    # ── Event handlers ─────────────────────────────────────────────

    def _handle_manual_scene(self, event_name, data, **kwargs):
        """Handle manual scene activation via HA service call."""
        self.log("[D001] Manual scene activation triggered")

        if not isinstance(data, dict):
            self.log("[D006] Invalid event data: {}".format(type(data).__name__))
            return

        service_data = data.get("service_data", {})
        scene_entity = service_data.get("entity_id")

        if not scene_entity:
            self.log("[D002] No scene entity found in service data")
            return

        scene_entities = (
            scene_entity if isinstance(scene_entity, list) else [scene_entity]
        )
        self.log("[D003] Processing {} scene entities".format(len(scene_entities)))

        for entity in scene_entities:
            if not entity.startswith("scene."):
                continue
            scene_name = entity.removeprefix("scene.")
            if scene_name in self.scenes:
                self.log("[D004] Manually activating scene '{}'".format(scene_name))
                self._start_scene(scene_name, immediate=True)
            else:
                self.log(
                    "[D005] Scene '{}' not found in configuration".format(scene_name)
                )

    def _handle_sun_pos(self, entity, attribute, old, new, **kwargs):
        """Handle sun position changes with throttling."""
        now = time.monotonic()
        if now - self._last_throttle_time < SUN_HANDLER_THROTTLE_SECONDS:
            return
        self._last_throttle_time = now

        elevation = self._get_sun_elevation()
        is_rising = self._get_sun_rising()

        if elevation is None or is_rising is None:
            return

        if self.solar.is_enabled:
            self._process_solar_transitions(elevation, is_rising)
        else:
            self._process_elevation_transitions(elevation, is_rising)

    # ── Sensor helpers ─────────────────────────────────────────────

    def _get_sun_elevation(self) -> float | None:
        """Read current sun elevation from sun.sun attribute, returning None on failure."""
        raw = self.get_state(SUN_ENTITY, attribute="elevation")
        if raw is None or str(raw) in HA_UNAVAILABLE_STATES:
            self.log("[S005] Sun elevation unavailable: '{}'".format(raw))
            return None
        try:
            return float(raw)
        except (ValueError, TypeError):
            self.log("[S006] Unparseable sun elevation: '{}'".format(raw))
            return None

    def _get_sun_rising(self) -> bool | None:
        """Read whether sun is currently rising from sun.sun attribute, returning None on failure."""
        raw = self.get_state(SUN_ENTITY, attribute="rising")
        if raw is None or str(raw) in HA_UNAVAILABLE_STATES:
            self.log("[S007] Sun rising sensor unavailable: '{}'".format(raw))
            return None
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            return raw.lower() in ("true", "1", "yes", "on")
        return bool(raw)

    def _get_solar_radiation(self) -> float | None:
        """Read solar radiation sensor, returning None on failure."""
        raw = self.get_state(self.solar.sensor)
        if raw is None or str(raw) in HA_UNAVAILABLE_STATES:
            self.log(
                "[S001] Solar sensor '{}' unavailable: '{}'".format(
                    self.solar.sensor, raw
                )
            )
            return None
        try:
            return float(raw)
        except (ValueError, TypeError):
            self.log(
                "[S002] Solar sensor '{}' unparseable: '{}'".format(
                    self.solar.sensor, raw
                )
            )
            return None

    # ── State transitions ──────────────────────────────────────────

    def _process_solar_transitions(self, elevation: float, is_rising: bool):
        """Process state transitions using solar radiation sensor."""
        light_level = self._get_solar_radiation()
        if light_level is None:
            return

        elev_threshold = self.solar.elevation_threshold
        light_threshold = self.solar.threshold

        if (
            self.current_state in ("morning", "late_morning")
            and is_rising
            and elevation > elev_threshold
            and light_level > light_threshold
        ):
            self._start_scene("day")
        elif (
            self.current_state in EVENING_FROM_STATES
            and not is_rising
            and (light_level < light_threshold or elevation < elev_threshold)
        ):
            self._start_scene("evening")
        else:
            self._log_no_transition(elevation, is_rising, light_level)

    def _process_elevation_transitions(self, elevation: float, is_rising: bool):
        """Process state transitions using elevation only."""
        elev_threshold = self.solar.elevation_threshold

        if (
            self.current_state in ("morning", "late_morning")
            and is_rising
            and elevation > elev_threshold
        ):
            self._start_scene("day")
        elif (
            self.current_state in EVENING_FROM_STATES
            and not is_rising
            and elevation < elev_threshold
        ):
            self._start_scene("evening")
        else:
            self._log_no_transition(elevation, is_rising)

    def _log_no_transition(
        self,
        elevation: float,
        is_rising: bool,
        light_level: float | None = None,
    ):
        """Log when no transition occurs, throttled to reduce noise."""
        self._no_transition_log_counter += 1
        if self._no_transition_log_counter % NO_TRANSITION_LOG_INTERVAL != 1:
            return

        if light_level is not None:
            self.log(
                "[S003] No transition: state={}, elev={:.1f}, rising={}, light={:.1f}".format(
                    self.current_state, elevation, is_rising, light_level
                )
            )
        else:
            self.log(
                "[S004] No transition: state={}, elev={:.1f}, rising={}".format(
                    self.current_state, elevation, is_rising
                )
            )

    def _calculate_state(self) -> str:
        """Calculate initial state based on current time and sun position.

        State order: night → morning → late_morning → day → evening → early_night → night
        """
        now = self.time()
        sunrise = self.sunrise().time()
        sunset = self.sunset().time()
        morning_start = self.parse_time(self.morning_start)
        night_start = self.parse_time(self.night_start)
        late_morning_start = (
            self.parse_time(self.late_morning_start)
            if self.late_morning_start
            else None
        )
        early_night_start = (
            self.parse_time(self.early_night_start)
            if self.early_night_start
            else None
        )

        if now <= morning_start:
            # Check if night_start is past midnight and we haven't reached it yet
            if night_start < morning_start and now < night_start:
                if early_night_start:
                    # If early_night_start is before midnight (> night_start in time
                    # ordering), it already passed yesterday, so state is early_night.
                    # If early_night_start is also past midnight, compare directly.
                    if early_night_start > night_start or now >= early_night_start:
                        return "early_night"
                return "evening"
            return "night"
        if now < sunrise:
            # After morning_start but before sunrise: morning or late_morning
            if late_morning_start and now >= late_morning_start:
                return "late_morning"
            return "morning"
        # When morning_start >= sunrise (summer), morning/late_morning states are
        # skipped in _calculate_state because the sun is already up. The scheduled
        # callbacks handle the morning scene activation at runtime.
        if now >= sunrise and now < sunset:
            return self._daytime_state(now, late_morning_start, early_night_start)
        if now >= sunset:
            # Handle night_start at or past midnight (e.g., 00:00):
            # when night_start <= sunset, evening/early_night runs from sunset until midnight
            if night_start <= sunset or now < night_start:
                if early_night_start and now >= early_night_start:
                    return "early_night"
                return "evening"
            return "night"
        return "night"

    def _daytime_state(
        self,
        now: datetime.time,
        late_morning_start: datetime.time | None,
        early_night_start: datetime.time | None,
    ) -> str:
        """State between sunrise and sunset, by the same rule the live transitions use.

        Sunrise alone is not "day": the running app leaves morning only when the sun is
        above the elevation threshold and, with a solar sensor, the light is above its
        threshold too. On 2026-11-09 an HA restart at 08:21 re-initialised the app 1 h after
        sunrise at 3.3 W/m2 (threshold 30); the clock-only rule chose "day" and turned 20
        lights off in a dark house. Without sun or sensor data this falls back to "day".
        """
        elevation = self._get_sun_elevation()
        rising = self._get_sun_rising()
        light = self._get_solar_radiation() if self.solar.is_enabled else None
        if elevation is None or rising is None or (self.solar.is_enabled and light is None):
            self.log("[S008] Init: sun or light data missing, assuming 'day'")
            return "day"
        elev_ok = elevation > self.solar.elevation_threshold
        light_ok = light is None or light > self.solar.threshold
        if rising:
            # Mirrors _process_*_transitions: morning/late_morning -> day.
            state = "day" if elev_ok and light_ok else (
                "late_morning"
                if late_morning_start and now >= late_morning_start
                else "morning"
            )
        else:
            # Mirrors day -> evening (light below threshold or sun below threshold).
            dark = elevation < self.solar.elevation_threshold or (
                light is not None and light < self.solar.threshold
            )
            state = "day"
            if dark:
                state = (
                    "early_night"
                    if early_night_start and now >= early_night_start
                    else "evening"
                )
        self.log(
            "[S008] Init after sunrise: state={}, elev={:.1f}, rising={}, light={}".format(
                state, elevation, rising, "n/a" if light is None else "{:.1f}".format(light)
            )
        )
        return state

    # ── Scene activation ───────────────────────────────────────────

    def _on_morning_schedule(self, **kwargs):
        """Scheduled morning callback."""
        if self.current_state == "day":
            return  # Already in day, no need to regress
        self._start_scene("morning")

    def _on_late_morning_schedule(self, **kwargs):
        """Scheduled late morning callback."""
        if self.current_state not in ("morning", "night"):
            return  # State has already advanced past late_morning
        self._start_scene("late_morning")

    def _on_early_night_schedule(self, **kwargs):
        """Scheduled early night callback.

        H-66: from any daytime state, not only evening. On a dark day the solar
        threshold is never reached, so there is no day and no evening; the old
        evening-only guard then skipped early_night silently (2026-12-02).
        """
        if self.current_state in ("early_night", "night"):
            return
        if self.current_state != "evening":
            self.log("[E010] early_night from '{}' (no evening today: a dark day)".format(
                self.current_state))
        self._start_scene("early_night")

    def _on_night_schedule(self, **kwargs):
        """Scheduled night callback."""
        if self.bedtime and self.current_state != "night":
            self._look_at_bedtime(planned=True)
        else:
            self._start_scene("night")

    # ── Night that follows bedtime ─────────────────────────────────

    def _look_at_bedtime(self, planned: bool = False, **kwargs) -> None:
        """Every minute, and when the ordinary night is due. The rules are in bedtime_night."""
        now = self.get_now()
        times = bedtime_night.times_of(self.bedtime, self.parse_time(self.night_start), now)
        if now.timestamp() >= times.latest + BEDTIME_OVER_S:
            return  # the app was down when night should have come, and now it is too late
        plan = self._tonights_plan(times.night)
        if self.current_state == "night" and now.timestamp() >= times.earliest and not plan["done"]:
            # Somebody started it by hand. That is tonight's night, also after a restart.
            self._bedtime_plan = (times.night, dict(bedtime_night.DONE))
            self._save_bedtime_plan({"night": times.night, **bedtime_night.DONE})
        if self.current_state == "night" or (now.timestamp() >= times.latest and not plan["waiting"] and not planned):
            return
        new, start, why = bedtime_night.step(
            plan, self._bedtime_answer(now.timestamp()), now.timestamp(), times, self.bedtime, random.uniform, planned)
        if why:
            self.log("[C002] Bedtime: {}".format(why.format(
                due=self._clock(new["due"]), latest=self._clock(times.latest))))
        if new != plan:
            self._bedtime_plan = (times.night, new)
            self._save_bedtime_plan({"night": times.night, **new})
        if start:
            self._start_scene("night")

    def _bedtime_answer(self, now: float) -> str | None:
        """in_bed, up, nobody_home, or None when the signal is missing, old or something else."""
        answer = irisone_bus.read_fact(self.get_state(self.bedtime.entity, attribute="all"), now)
        return answer if answer in (bedtime_night.IN_BED, bedtime_night.UP, bedtime_night.NOBODY) else None

    def _clock(self, epoch: float | None) -> str:
        if epoch is None:
            return "-"
        return datetime.datetime.fromtimestamp(epoch, self.get_now().tzinfo).strftime("%H:%M")

    def _state_after_restart(self, calculated: str) -> str:
        """The clock's answer, corrected for a night that came early or still waits."""
        now = self.get_now()
        last_scene, last_at = self._load_scene_record()
        applied = None if last_at is None else datetime.datetime.fromtimestamp(last_at, now.tzinfo)
        early = came_early(calculated, last_scene, applied, now)
        if early:
            self.log("[A014] Restart: '{}' has already started, the clock says '{}'".format(early, calculated))
            calculated = early
        if not self.bedtime:
            return calculated
        times = bedtime_night.times_of(self.bedtime, self.parse_time(self.night_start), now)
        state = bedtime_night.scene_after_restart(
            calculated, self._tonights_plan(times.night), now.timestamp(), times, last_scene, last_at,
            "early_night" if self.early_night_start else "evening")
        if state != calculated:
            self.log("[C003] Restart: '{}' tonight, not '{}' as the clock says".format(state, calculated))
        return state

    def _tonights_plan(self, night: str) -> dict:
        """The file is only for restarts, so a full disk costs nothing until the next one."""
        if self._bedtime_plan is None or self._bedtime_plan[0] != night:
            self._bedtime_plan = (night, self._load_bedtime_plan(night))
        return self._bedtime_plan[1]

    def _load_bedtime_plan(self, night: str) -> dict:
        try:
            with open(self.bedtime_file) as handle:
                return bedtime_night.clean_plan(json.load(handle), night)
        except FileNotFoundError:
            return dict(bedtime_night.EMPTY)
        except (OSError, ValueError) as exc:
            self.log("[C004] Tonight's bedtime plan is unreadable ({}); starting over".format(exc), level="WARNING")
            return dict(bedtime_night.EMPTY)

    def _save_bedtime_plan(self, plan: dict) -> None:
        tmp = "{}.tmp".format(self.bedtime_file)
        try:
            with open(tmp, "w") as handle:
                json.dump(plan, handle)
            os.replace(tmp, self.bedtime_file)
        except OSError as exc:
            self.log("[C005] Could not save tonight's bedtime plan ({})".format(exc), level="WARNING")

    def _start_scene(self, scene_name: str, *, immediate: bool = False):
        """Transition to a new scene and activate it.

        Args:
            scene_name: Name of the scene to activate.
            immediate: If True, control entities immediately (no stagger).
                       Used for manual triggers and initialization.
        """
        if scene_name == "evening" and self.current_state in ("early_night", "night"):
            self.log(
                "[E002] Blocked evening transition: already in {}".format(
                    self.current_state
                )
            )
            return

        if scene_name == self.current_state and not immediate:
            self.log(
                "[E003] Skipped transition: already in '{}'".format(scene_name)
            )
            return

        # Cancel any pending staggered timers from the previous scene. The list also
        # holds timers that have already run, so silent=True: AppDaemon otherwise
        # logs "Invalid callback handle" for each (42 a night, H-71).
        for handle in self._pending_timers:
            self.cancel_timer(handle, silent=True)
        self._pending_timers.clear()

        self.log("[E001] Transitioning to scene '{}'".format(scene_name))
        self.current_state = scene_name
        self._pending = []  # the new scene's own commands replace the old ones
        if scene_name in STATE_ORDER:  # manual test scenes are not part of the day
            self._save_scene_record(scene_name)
        self.set_state(TIME_STATE_ENTITY, state=scene_name, replace=True)  # T-78
        self._set_intent(scene_name)
        self._no_transition_log_counter = 0
        self._activate_scene(scene_name, immediate=immediate)

    def _set_intent(self, scene_name: str) -> None:
        """H-78: the expectation is what the CURRENT scene commands, nothing more.

        Scenes are deltas, and groups a scene does not name are left to people on
        purpose (specific_lightning), so the cumulative state is not claimed.
        """
        if not self.publish_intent:
            return
        entities = (self._collect_scene_entities(scene_name)
                    if scene_name in self.scenes else [])
        self._intent = {ec.entity_id: "on" if ec.target_state else "off" for ec in entities}
        self._intent_since = self.get_now()
        self._publish_intent()

    def _publish_intent(self, **kwargs) -> None:
        """Write irisone.intent_<app>; hourly heartbeat keeps it fresh (6 h max age)."""
        if not self.publish_intent or self._intent_since is None:
            return
        try:
            state, attrs = state_intent.build_intent(
                self.name, self.get_now(), self._intent, self._intent_since)
            self.set_state(state_intent.intent_entity(self.name), state=state,
                           attributes=attrs, replace=True, check_existence=False)
        except (TypeError, AttributeError, NameError):
            raise
        except Exception as exc:
            self.log("[I001] Could not publish the intent: {}".format(exc), level="WARNING")

    def _load_scene_record(self) -> tuple[str | None, float | None]:
        """The last scene applied and when (epoch), or (None, None)."""
        try:
            with open(self.scene_state_file) as handle:
                data = json.load(handle)
            at = float(data["at"])
            if not 0 <= at < 1e11:  # also NaN, and a time in milliseconds
                raise ValueError("the time {} makes no sense".format(at))
            return str(data["scene"]), at
        except FileNotFoundError:
            return None, None
        except (OSError, ValueError, KeyError, TypeError, OverflowError) as exc:
            self.log("[F011] Scene record unreadable ({}); full replay".format(exc),
                     level="WARNING")
            return None, None

    def _load_unsent_commands(self) -> list[dict]:
        """T-80: the staggered commands the last scene had not sent yet."""
        try:
            with open(self.scene_state_file) as handle:
                raw = json.load(handle).get("pending") or []
            return [
                {"entity": str(u["entity"]), "target": bool(u["target"]),
                 "before": u.get("before"), "area": str(u.get("area", "unknown")),
                 "group": str(u.get("group", ""))}
                for u in raw
            ]
        except FileNotFoundError:
            return []
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            self.log("[F011] Scene record unreadable ({}); no resume".format(exc),
                     level="WARNING")
            return []

    def _save_scene_record(self, scene_name: str) -> None:
        """Record the scene just applied. A failed write only costs a full replay."""
        tmp = "{}.tmp".format(self.scene_state_file)
        try:
            with open(tmp, "w") as handle:
                json.dump({"scene": scene_name, "at": time.time(),
                           "pending": self._pending}, handle)
            os.replace(tmp, self.scene_state_file)
        except OSError as exc:
            self.log("[F012] Could not save the scene record ({})".format(exc),
                     level="WARNING")

    def _activate_cumulative_state(self, target_state: str, chain_names=None) -> set[str]:
        """Replay all scenes from night through target_state to build cumulative state.

        Scenes are deltas: each only defines the groups it changes. On init, we
        must merge all predecessor scenes to reconstruct the full lighting state.
        For example, early_night only sets bedroom=off, but general/night lighting
        should be on (set by the evening scene earlier in the chain).
        """
        if target_state not in STATE_ORDER:
            self.log(
                "[F006] State '{}' not in state order, "
                "activating directly".format(target_state)
            )
            if target_state in self.scenes:
                self._activate_scene(target_state, immediate=True)
            return set()

        if chain_names is None:
            chain_names = STATE_ORDER[: STATE_ORDER.index(target_state) + 1]
        # Walk the chain (night -> ... -> target_state, or only the missed
        # scenes after a restart, T-79), merging group states
        merged: dict[str, bool] = {}
        chain = []
        for state_name in chain_names:
            if state_name in self.scenes:
                for group_name, target in self.scenes[state_name].items():
                    merged[group_name] = target
                chain.append(state_name)

        self.log(
            "[F007] Cumulative init for '{}': replayed {} scenes ({}), "
            "{} groups to control".format(
                target_state, len(chain), " -> ".join(chain), len(merged)
            )
        )

        # Build EntityControl list from the merged state
        entities: list[EntityControl] = []
        for group_name, target in merged.items():
            group_id = "group.{}".format(group_name)

            if group_id in self.group_area_entities:
                for area, area_entities in self.group_area_entities[group_id].items():
                    for entity_id in area_entities:
                        entities.append(
                            EntityControl(
                                entity_id=entity_id,
                                target_state=target,
                                area=area,
                                group=group_name,
                            )
                        )
            else:
                for entity_id in self.groups.get(group_id, []):
                    entities.append(
                        EntityControl(
                            entity_id=entity_id,
                            target_state=target,
                            area=self.entity_to_area.get(entity_id, NO_ROOM),
                            group=group_name,
                        )
                    )

        if not entities:
            self.log("[F008] No entities to control after cumulative merge")
            return set()

        self.log(
            "[F009] Immediate control for {} entities (cumulative)".format(
                len(entities)
            )
        )
        for ec in entities:
            self._turn_onoff(entity=ec.entity_id, state=ec.target_state)
        return {ec.entity_id for ec in entities}

    def _activate_scene(self, scene_name: str, *, immediate: bool = False):
        """Activate a scene by controlling its group entities."""
        self.log(
            "[F001] Activating scene '{}' (immediate={})".format(
                scene_name, immediate
            )
        )

        if scene_name not in self.scenes:
            self.log("[F002] Scene '{}' not in configuration".format(scene_name))
            return

        entities = self._collect_scene_entities(scene_name)
        self.log(
            "[F003] Scene '{}': {} entities to control".format(
                scene_name, len(entities)
            )
        )
        self._audit_scene_entities(scene_name, entities)

        if not entities:
            return

        if immediate:
            self.log(
                "[F004] Immediate control for {} entities".format(len(entities))
            )
            for ec in entities:
                self._turn_onoff(entity=ec.entity_id, state=ec.target_state)
            self._schedule_verification(scene_name, entities, 0.0)
        else:
            self.log(
                "[F005] Staggered control for {} entities".format(len(entities))
            )
            last = self._execute_staggered_control(entities)
            self._schedule_verification(scene_name, entities, last)

    def _collect_scene_entities(self, scene_name: str) -> list[EntityControl]:
        """Collect all entities for a scene with their target states."""
        entities: list[EntityControl] = []
        scene_config = self.scenes[scene_name]

        for group_name, target_state in scene_config.items():
            group_id = f"group.{group_name}"

            if group_id in self.group_area_entities:
                for area, area_entities in self.group_area_entities[group_id].items():
                    for entity_id in area_entities:
                        entities.append(
                            EntityControl(
                                entity_id=entity_id,
                                target_state=target_state,
                                area=area,
                                group=group_name,
                            )
                        )
            else:
                for entity_id in self.groups.get(group_id, []):
                    entities.append(
                        EntityControl(
                            entity_id=entity_id,
                            target_state=target_state,
                            area=self.entity_to_area.get(entity_id, NO_ROOM),
                            group=group_name,
                        )
                    )

        return entities

    def _execute_staggered_control(self, entities: list[EntityControl]) -> float:
        """Schedule entity control with randomised area-based staggering.

        Returns the largest delay scheduled, so the caller knows when the last
        command will have landed and can verify the result after it.
        """
        self.log("[G001] Starting staggered control")

        if not entities:
            self.log("[G002] No entities to control")
            return 0.0

        # Group by area
        area_groups: dict[str, list[EntityControl]] = {}
        for ec in entities:
            area_groups.setdefault(ec.area, []).append(ec)

        areas = list(area_groups)
        random.shuffle(areas)
        self.log("[G007] Randomised area order: {}".format(areas))

        current_delay = 0.0
        max_delay = 0.0
        pending: list[dict] = []

        for area in areas:
            area_entities = area_groups[area]
            self.log(
                "[G008] Area '{}': {} entities".format(area, len(area_entities))
            )

            entity_delay = current_delay
            for i, ec in enumerate(area_entities):
                if i > 0:
                    entity_delay += random.uniform(
                        self.stagger.light_delay_min,
                        self.stagger.light_delay_max,
                    )

                self.log(
                    "[G010] {} (state={}, group={}) scheduled in {:.1f}s".format(
                        ec.entity_id, ec.target_state, ec.group, entity_delay
                    )
                )

                handle = self.run_in(
                    self._stagger_step,
                    entity_delay,
                    entity=ec.entity_id,
                    state=ec.target_state,
                )
                self._pending_timers.append(handle)
                pending.append({
                    "entity": ec.entity_id, "target": ec.target_state,
                    "before": self.get_state(ec.entity_id),
                    "area": ec.area, "group": ec.group,
                })
                max_delay = max(max_delay, entity_delay)

            if len(areas) > 1:
                current_delay += random.uniform(
                    self.stagger.room_delay_min,
                    self.stagger.room_delay_max,
                )

        self.log(
            "[G013] Staggered control scheduled, last command in {:.0f}s".format(
                max_delay
            )
        )
        # T-80: written before the first command, so a restart from here on
        # knows what is still to be sent.
        self._pending = pending
        self._persist_unsent()
        return max_delay

    def _persist_unsent(self) -> None:
        """Save the unsent list with the day's scene; manual test scenes are
        not part of the day and must not become the record (T-79)."""
        if self.current_state in STATE_ORDER:
            self._save_scene_record(self.current_state)

    def _stagger_step(self, **kwargs):
        """One staggered command, then strike it from the unsent list."""
        self._turn_onoff(**kwargs)
        entity, state = kwargs.get("entity"), kwargs.get("state")
        for i, unsent in enumerate(self._pending):
            if unsent["entity"] == entity and unsent["target"] == state:
                del self._pending[i]
                self._persist_unsent()
                break

    def _resume_unsent(self, **kwargs):
        """T-80: send what an interrupted scene never sent, unless a person
        changed that light since the scene started."""
        unsent, self._pending = self._pending, []
        sent: list[EntityControl] = []
        skipped = already = 0
        for u in unsent:
            current = self.get_state(u["entity"])
            verdict = resume_decision(u.get("before"), current, u["target"])
            if verdict == "skip":
                skipped += 1
                self.log(
                    "[F014] {} not resumed: it was {} when the scene started and is "
                    "{} now, so someone changed it".format(u["entity"], u.get("before"), current))
            elif verdict == "already":
                already += 1
            else:
                self._turn_onoff(entity=u["entity"], state=u["target"])
                sent.append(EntityControl(u["entity"], u["target"], u["area"], u["group"]))
        self._persist_unsent()
        self.log(
            "[F015] Interrupted scene resumed: {} sent, {} already right, {} left "
            "as a person set them".format(len(sent), already, skipped))
        self._schedule_verification(self.current_state, sent, 0.0)

    def _turn_onoff(self, **kwargs):
        """Turn an entity on or off, and be honest about whether it can land."""
        entity = kwargs.get("entity")
        state = kwargs.get("state")

        if not entity or state is None:
            self.log(
                "[H004] Invalid call: entity={}, state={}".format(entity, state)
            )
            return

        # Read reachability BEFORE commanding. The command is still issued
        # either way, so a device that comes back finds the right state waiting
        # for it -- what changes is that an unreachable entity no longer gets
        # logged as a success. "[H001] Turned ON" against a dead entity is
        # precisely the line that let bedroom_lightning look healthy for weeks
        # while commanding nothing at all.
        reachable, why = self._entity_reachability(entity)

        try:
            if state:
                self.turn_on(entity)
            else:
                self.turn_off(entity)
        except Exception as exc:
            if isinstance(exc, (TypeError, AttributeError, NameError)):
                raise  # Programming error, do not swallow
            self.log(
                "[H003] Failed to control {}: {} ({})".format(
                    entity, exc, type(exc).__name__
                ),
                level="ERROR",
            )
            return

        if not reachable:
            verdict, _entry = self._absence_verdict(entity)
            if verdict != "expected":
                self.log(
                    "[U008] Commanded {} {} but it is {} -- the command cannot "
                    "have taken effect".format(
                        entity, "ON" if state else "OFF", why
                    ),
                    level="WARNING",
                )
            return

        if state:
            self.log("[H001] Turned ON: {}".format(entity))
        else:
            self.log("[H002] Turned OFF: {}".format(entity))
