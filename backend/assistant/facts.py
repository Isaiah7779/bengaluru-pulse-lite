"""Facts lane: live, historical and trend traffic, comparisons, forecasts and weather.

Every value comes from an authoritative V2 component (docs/v3/RAG_SAFETY.md §1):

* traffic   `traffic_observations` via `traffic.state_engine` (TomTom Flow, collected), or,
            when the collected reading is older than `rag_live_max_age_minutes`, one
            on-demand TomTom Flow Segment request per monitored point (quota-guarded)
* incidents published, active rows of `incidents` (never presented as the cause of a speed)
* history   collected observations over a past window (averages of real readings)
* trend     the change between real readings over the last TREND_HOURS (not a projection)
* forecasts `forecasting.predictor` (active, chronologically evaluated model only)
* weather   `weather.service.WeatherService` (Open-Meteo, collected or live)

Freshness labels: a reading at most `rag_live_max_age_minutes` old is *current*; one up to
`observation_stale_minutes` old that could not be refreshed is shown as an *aging* reading
with its age; anything older is not used for current traffic. Readings dated more than
FUTURE_TOLERANCE in the future are rejected.

Nothing here estimates, interpolates or substitutes a value. Missing data is reported with
its reason (rule 4). `verify_numbers` checks every number in a facts answer against the
data it quotes before the answer is returned.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from assistant.intent import HistoryWindow, Place
from core.settings import Settings
from db.models import TrafficObservation, TrafficSegment, WeatherObservation
from routing.geometry import haversine_m
from traffic.segments import MONITORED_POINTS
from traffic.state_engine import active_incidents, congestion_level, latest_segment_state

logger = logging.getLogger("pulse.assistant.facts")

IST = timezone(timedelta(hours=5, minutes=30), "IST")
INCIDENT_RADIUS_M = 2500
HISTORY_DAYS = 7
MIN_HISTORY_READINGS = 3
MAX_LIVE_CALLS = 3  # on-demand TomTom requests per question
FUTURE_TOLERANCE = timedelta(minutes=5)
TREND_HOURS = 2
TREND_MIN_GAP_MINUTES = 20
STEADY_POINTS = 5  # a change smaller than this many percentage points is "roughly steady"
LEVEL_WORDS = {
    "FREE": "free-flowing", "MODERATE": "moderate", "HEAVY": "heavy", "SEVERE": "severe", "CLOSED": "closed",
}


@dataclass
class Reading:
    code: str
    point: str  # monitored point name
    kind: str  # "collected" | "live_request"
    observed_at: datetime
    current_speed_kmph: float
    free_flow_speed_kmph: float
    speed_ratio: float
    road_closure: bool = False
    freshness: str = "current"  # "current" | "aging"

    @property
    def level(self) -> str:
        return congestion_level(self.speed_ratio, self.road_closure)

    def age_minutes(self, now: datetime) -> int:
        return max(0, round((now - self.observed_at).total_seconds() / 60))


@dataclass
class Lookup:
    place: Place
    reading: Optional[Reading] = None
    missing: Optional[str] = None  # reason, when there is no usable reading
    stale: Optional[Reading] = None  # the last collected reading, when it is too old to use
    note: Optional[str] = None  # why an aging reading could not be refreshed


@dataclass
class FactsAnswer:
    lines: List[str]
    sources: List[Dict[str, Any]] = field(default_factory=list)
    no_data: bool = False  # nothing could be reported
    allow: List[str] = field(default_factory=list)  # fixed context whose numbers may appear (limits, reasons)
    refusal_code: str = "no_live_data"


def ist(ts: datetime) -> str:
    return ts.astimezone(IST).strftime("%d %b %Y, %H:%M IST")


def pct(ratio: float) -> int:
    return round(ratio * 100)


def _run(coro):
    """Run a provider coroutine from the synchronous ask path (FastAPI runs it in a worker thread)."""

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    coro.close()
    raise RuntimeError("live provider call skipped: already inside an event loop")


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- evidence check

_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_TIME_KEYS = ("observed_at", "target_time", "first_observed_at", "last_observed_at", "earlier_observed_at")


def _evidence_tokens(values: Iterable[Any], key: str = "") -> set:
    out: set = set()
    for v in values:
        if isinstance(v, dict):
            for k, x in v.items():
                out |= _evidence_tokens([x], k)
        elif isinstance(v, (list, tuple)):
            out |= _evidence_tokens(v, key)
        elif isinstance(v, bool) or v is None:
            continue
        elif isinstance(v, (int, float)):
            forms = {f"{v:g}", str(round(v)), f"{v:.1f}", f"{v:.2f}", f"{v:.3f}"}
            if "ratio" in key:
                forms.add(str(pct(v)))
            for f in forms:
                out |= set(_NUM.findall(f))
        else:
            text = str(v)
            out |= set(_NUM.findall(text))
            if key in _TIME_KEYS:
                try:
                    out |= set(_NUM.findall(ist(datetime.fromisoformat(text))))
                except ValueError:
                    pass
    return out


def verify_numbers(lines: Sequence[str], sources: Sequence[Dict[str, Any]], allow: Sequence[str] = ()) -> bool:
    """Every number in the facts lines must come from the quoted data or the fixed context (rule 1)."""

    evidence = _evidence_tokens(list(sources)) | _evidence_tokens(list(allow))
    return all(n in evidence for n in _NUM.findall("\n".join(lines)))


# --------------------------------------------------------------------------- traffic access

class TrafficFacts:
    """Per-question access to collected and live traffic (one state query, bounded live calls)."""

    def __init__(self, session: Session, settings: Settings, tomtom=None, now: Optional[datetime] = None) -> None:
        self.session = session
        self.settings = settings
        self.now = now or datetime.now(timezone.utc)
        self._state: Optional[Dict[str, Dict[str, Any]]] = None
        self._tomtom = tomtom
        self.live_calls = 0

    @property
    def limits(self) -> List[str]:
        """Configured limits that appear in fixed answer text."""

        return [str(self.settings.observation_stale_minutes), str(self.settings.rag_live_max_age_minutes),
                f"{INCIDENT_RADIUS_M / 1000:g}", str(HISTORY_DAYS), str(len(MONITORED_POINTS)), str(TREND_HOURS)]

    # -- collected state ---------------------------------------------------------------
    def state(self) -> Dict[str, Dict[str, Any]]:
        if self._state is None:
            self._state = {s["code"]: s for s in latest_segment_state(self.session, self.settings.observation_stale_minutes)}
        return self._state

    def _valid_time(self, ts: datetime, code: str) -> bool:
        if ts - self.now > FUTURE_TOLERANCE:
            logger.warning("ignoring a reading dated in the future for %s (%s)", code, ts.isoformat())
            return False
        return True

    def _collected(self, code: str) -> Optional[Reading]:
        item = self.state().get(code)
        obs = (item or {}).get("observation")
        if not obs:
            return None
        observed = _aware(datetime.fromisoformat(obs["observed_at"]))
        if not self._valid_time(observed, code):
            return None
        return Reading(code, item["name"], "collected", observed, obs["current_speed_kmph"],
                       obs["free_flow_speed_kmph"], obs["speed_ratio"], bool(obs["road_closure"]))

    def readings_between(self, code: str, start: datetime, end: datetime) -> List[Reading]:
        rows = self.session.execute(
            select(TrafficObservation, TrafficSegment.name)
            .join(TrafficSegment, TrafficSegment.id == TrafficObservation.segment_id)
            .where(TrafficSegment.code == code, TrafficObservation.observed_at >= start,
                   TrafficObservation.observed_at < end)
            .order_by(TrafficObservation.observed_at)
        ).all()
        out = []
        for obs, name in rows:
            ts = _aware(obs.observed_at)
            if self._valid_time(ts, code):
                out.append(Reading(code, name, "collected", ts, obs.current_speed_kmph, obs.free_flow_speed_kmph,
                                   obs.speed_ratio, bool(obs.road_closure)))
        return out

    # -- on-demand TomTom ------------------------------------------------------------------
    @property
    def tomtom(self):
        if self._tomtom is None:
            from providers.tomtom import TomTomProvider

            self._tomtom = TomTomProvider(self.settings)
        return self._tomtom

    def _live(self, code: str) -> Tuple[Optional[Reading], Optional[str]]:
        if not self.settings.rag_live_tomtom_enabled:
            return None, "on-demand TomTom requests are turned off for the assistant"
        if not self.tomtom.configured:
            return None, "TomTom is not configured on this server"
        if self.live_calls >= MAX_LIVE_CALLS:
            return None, "the per-question limit of live TomTom requests was reached"
        from providers.tomtom import ProviderError

        name, lat, lon = MONITORED_POINTS[code]
        self.live_calls += 1
        try:
            r = _run(self.tomtom.flow_segment(lat, lon, purpose="assistant"))
        except ProviderError as exc:  # messages never contain the key
            logger.warning("assistant live TomTom request failed: %s", exc)
            return None, f"the live TomTom request failed ({exc})"
        except Exception as exc:  # noqa: BLE001 - any failure is reported, never filled
            logger.warning("assistant live TomTom request failed: %s", type(exc).__name__)
            return None, "the live TomTom request failed"
        fetched = _aware(r.fetched_at)
        if not self._valid_time(fetched, code) or not r.free_flow_speed_kmph:
            return None, "the live TomTom response was not usable"
        return Reading(code, name, "live_request", fetched, r.current_speed_kmph,
                       r.free_flow_speed_kmph, r.speed_ratio, bool(r.road_closure)), None

    def lookup(self, place: Place, allow_live: bool = True) -> Lookup:
        if not place.monitored:
            return Lookup(place, missing="no_monitored_point")
        code = place.codes[0]
        collected = self._collected(code)
        if collected and collected.age_minutes(self.now) <= self.settings.rag_live_max_age_minutes:
            return Lookup(place, collected)
        reason = None
        if allow_live:
            live, reason = self._live(code)
            if live:
                return Lookup(place, live)
        if collected and collected.age_minutes(self.now) <= self.settings.observation_stale_minutes:
            collected.freshness = "aging"  # shown with its age, never as current traffic
            return Lookup(place, collected, note=reason)
        why = "no reading has been collected for this point yet" if collected is None else (
            f"the last collected reading is older than {self.settings.observation_stale_minutes} minutes")
        if reason:
            why += f", and {reason}"
        return Lookup(place, missing=why, stale=collected)

    # -- other collected facts -------------------------------------------------------------
    def incidents_near(self, code: str) -> List[Any]:
        _, lat, lon = MONITORED_POINTS[code]
        return [i for i in active_incidents(self.session, limit=1000)
                if haversine_m((lon, lat), (i.lon, i.lat)) <= INCIDENT_RADIUS_M]

    def history(self, code: str) -> Optional[Tuple[float, int]]:
        """Mean speed ratio and reading count over the last HISTORY_DAYS (collected readings only)."""

        since = self.now - timedelta(days=HISTORY_DAYS)
        row = self.session.execute(
            select(func.avg(TrafficObservation.speed_ratio), func.count(TrafficObservation.id))
            .join(TrafficSegment, TrafficSegment.id == TrafficObservation.segment_id)
            .where(TrafficSegment.code == code, TrafficObservation.observed_at >= since,
                   TrafficObservation.observed_at <= self.now + FUTURE_TOLERANCE)
        ).one()
        return (float(row[0]), int(row[1])) if row[1] else None

    def segment_id(self, code: str) -> Optional[int]:
        return (self.state().get(code) or {}).get("segment_id")

    # -- formatting --------------------------------------------------------------------
    def _speeds(self, r: Reading) -> str:
        if r.road_closure:
            return "TomTom reports the road as closed"
        return (f"{LEVEL_WORDS[r.level]} traffic, {r.current_speed_kmph:g} km/h against a free-flow speed of "
                f"{r.free_flow_speed_kmph:g} km/h ({pct(r.speed_ratio)}% of free-flow)")

    def describe(self, r: Reading) -> str:
        when = ist(r.observed_at)
        if r.freshness == "aging":
            return (f"{r.point}: no current reading. The latest collected TomTom reading is "
                    f"{r.age_minutes(self.now)} min old ({when}): {self._speeds(r)}. It may not reflect traffic now.")
        if r.kind == "live_request":
            basis = f"live TomTom request at {when}"
        else:
            basis = f"collected TomTom reading from {when}, {r.age_minutes(self.now)} min ago"
        return f"{r.point}: {self._speeds(r)}; {basis}."

    def source(self, r: Reading, place: Optional[Place] = None) -> Dict[str, Any]:
        return {
            "kind": "live_observation",
            "provider": "TomTom Traffic Flow",
            "label": f"{r.point}" + (f" (for {place.name})" if place else ""),
            "observed_at": r.observed_at.isoformat(),
            "age_minutes": r.age_minutes(self.now),
            "freshness": r.freshness,
            "retrieval": "on-demand request" if r.kind == "live_request" else "collected by Bengaluru Pulse",
            "current_speed_kmph": r.current_speed_kmph,
            "free_flow_speed_kmph": r.free_flow_speed_kmph,
            "speed_ratio": round(r.speed_ratio, 3),
            "percent_of_free_flow": pct(r.speed_ratio),
            "congestion": r.level,
        }


COVERAGE = ("Coverage: each place is one TomTom monitored sample point on a major road, "
            "not every street in the area.")
NO_CAUSE = ("Bengaluru Pulse reports observed speeds and published incidents only; it does not know why "
            "traffic is slow at a point.")


def _missing_line(lookup: Lookup) -> str:
    if lookup.missing == "no_monitored_point":
        return (f"{lookup.place.name}: Bengaluru Pulse has no monitored traffic point here, so there is no live "
                "reading. I won't substitute a nearby point or a documented figure.")
    line = f"{lookup.place.name}: live traffic data is currently unavailable ({lookup.missing})."
    if lookup.stale:
        line += f" The last collected reading is from {ist(lookup.stale.observed_at)} and is too old to describe current traffic."
    return line


def _reasons(lookups: Sequence[Lookup]) -> List[str]:
    """Fixed text quoted in missing-data lines (reasons and the time of a too-old reading)."""

    out = [x for lk in lookups for x in (lk.missing, lk.note) if x]
    return out + [ist(lk.stale.observed_at) for lk in lookups if lk.stale]


def _incident_lines(tf: TrafficFacts, r: Reading) -> Tuple[List[str], List[Dict[str, Any]]]:
    near = tf.incidents_near(r.code)
    if not near:
        return ["- Incidents: none published within 2.5 km of this point."], []
    latest = max(_aware(i.last_seen_at) for i in near)
    cats = ", ".join(sorted({i.category.replace('_', ' ') for i in near}))
    line = (f"- Incidents: {len(near)} active within 2.5 km of this point ({cats}); last seen {ist(latest)} "
            "(TomTom and verified community reports). They are not confirmed as the cause of the speeds above.")
    return [line], [{"kind": "live_observation", "provider": "Incidents (TomTom + verified community)",
                     "label": f"near {r.point}", "observed_at": latest.isoformat(), "count": len(near)}]


def live_traffic(tf: TrafficFacts, places: Sequence[Place], why: bool = False) -> FactsAnswer:
    if not places:
        return citywide(tf, title="Traffic at Bengaluru Pulse's monitored points")
    lines = ["Current traffic (TomTom readings):"]
    sources: List[Dict[str, Any]] = []
    lookups = [tf.lookup(p) for p in places[:MAX_LIVE_CALLS]]
    found = 0
    for lk in lookups:
        if lk.reading is None:
            lines.append(f"- {_missing_line(lk)}")
            continue
        found += 1
        if lk.reading.freshness == "aging" and lk.note:
            lines.append(f"- {lk.place.name}: a fresh reading could not be fetched ({lk.note}).")
        lines.append(f"- {tf.describe(lk.reading)}")
        sources.append(tf.source(lk.reading, lk.place))
        inc_lines, inc_sources = _incident_lines(tf, lk.reading)
        lines += inc_lines
        sources += inc_sources
    if found:
        lines.append(COVERAGE)
        if why:
            lines.append(NO_CAUSE)
    return FactsAnswer(lines, sources, no_data=found == 0, allow=tf.limits + _reasons(lookups))


def _current_collected(tf: TrafficFacts) -> List[Reading]:
    out = []
    for code in MONITORED_POINTS:
        r = tf._collected(code)
        if r and r.age_minutes(tf.now) <= tf.settings.observation_stale_minutes:
            if r.age_minutes(tf.now) > tf.settings.rag_live_max_age_minutes:
                r.freshness = "aging"
            out.append(r)
    return out


def citywide(tf: TrafficFacts, title: str, ranking: bool = False) -> FactsAnswer:
    """Monitored points with a recent collected reading (no live fan-out across all points)."""

    readings = _current_collected(tf)
    if not readings:
        return FactsAnswer([
            "Live traffic data is currently unavailable: no monitored point has a TomTom reading from the last "
            f"{tf.settings.observation_stale_minutes} minutes (the collector may not have run). I won't substitute "
            "documentation or historical figures for live traffic."], no_data=True, allow=tf.limits)
    readings.sort(key=lambda r: (not r.road_closure, r.speed_ratio))
    newest = max(r.observed_at for r in readings)
    lines = [f"{title} (latest collected TomTom readings, newest from {ist(newest)}; {len(readings)} of "
             f"{len(MONITORED_POINTS)} points have a reading from the last {tf.settings.observation_stale_minutes} minutes):"]
    lines.append("Most congested in the latest readings:")
    lines += [f"- {tf.describe(r)}" for r in readings[:3]]
    least = readings[max(3, len(readings) - 2):] if ranking else []  # never repeats a point listed above
    if least:
        lines.append("Least congested in the latest readings:")
        lines += [f"- {tf.describe(r)}" for r in least]
    lines.append("Only monitored sample points are compared; areas without a point are not covered.")
    shown = readings[:3] + least
    return FactsAnswer(lines, [tf.source(r) for r in shown],
                       allow=tf.limits + [str(len(readings)), newest.isoformat(), ist(newest)])


def comparison(tf: TrafficFacts, places: Sequence[Place]) -> FactsAnswer:
    if len(places) < 2:
        return citywide(tf, title="Congestion across Bengaluru Pulse's monitored points", ranking=True)
    lookups = [tf.lookup(p) for p in places[:MAX_LIVE_CALLS]]
    lines = ["Current traffic (TomTom readings):"]
    sources: List[Dict[str, Any]] = []
    for lk in lookups:
        if lk.reading:
            lines.append(f"- {tf.describe(lk.reading)}")
            sources.append(tf.source(lk.reading, lk.place))
        else:
            lines.append(f"- {_missing_line(lk)}")
    have = [lk for lk in lookups if lk.reading and lk.reading.freshness == "current"]
    if len(have) >= 2:
        ranked = sorted(have, key=lambda lk: (not lk.reading.road_closure, lk.reading.speed_ratio))
        worst, best = ranked[0], ranked[-1]
        if pct(worst.reading.speed_ratio) == pct(best.reading.speed_ratio):
            lines.append("Comparison: both points are moving at the same share of their free-flow speed right now.")
        else:
            lines.append(f"Comparison: {worst.place.name} is more congested right now "
                         f"({pct(worst.reading.speed_ratio)}% of free-flow speed against "
                         f"{pct(best.reading.speed_ratio)}% at {best.place.name}).")
        gap = round(abs((worst.reading.observed_at - best.reading.observed_at).total_seconds()) / 60)
        if gap > 30:
            lines.append(f"Note: the two readings were taken {gap} minutes apart.")
    else:
        lines.append("Comparison: not possible right now, because a current reading is missing for at least one place.")
        gap = 0
    hist_lines = []
    for lk in lookups:
        if not lk.place.monitored:
            continue
        h = tf.history(lk.place.codes[0])
        if h:
            hist_lines.append(f"- {lk.place.name}: average {pct(h[0])}% of free-flow speed over {h[1]} collected "
                              f"readings in the last {HISTORY_DAYS} days.")
            sources.append({"kind": "historical_observation", "provider": "TomTom Traffic Flow (collected)",
                            "label": f"{lk.place.name}, last {HISTORY_DAYS} days", "readings": h[1],
                            "mean_speed_ratio": round(h[0], 3), "mean_percent_of_free_flow": pct(h[0])})
    if hist_lines:
        lines.append("Historical (collected readings, not current traffic and not a forecast):")
        lines += hist_lines
    lines.append(COVERAGE)
    any_reading = any(lk.reading for lk in lookups)
    return FactsAnswer(lines, sources, no_data=not any_reading and not hist_lines,
                       allow=tf.limits + _reasons(lookups) + [str(gap)])


# --------------------------------------------------------------------------- history

def _window_bounds(tf: TrafficFacts, w: HistoryWindow) -> Tuple[datetime, datetime]:
    if w.yesterday:
        today = tf.now.astimezone(IST).replace(hour=0, minute=0, second=0, microsecond=0)
        return (today - timedelta(days=1)).astimezone(timezone.utc), today.astimezone(timezone.utc)
    return tf.now - timedelta(days=w.days), tf.now + FUTURE_TOLERANCE


def _in_hour(r: Reading, hour: Optional[int]) -> bool:
    return hour is None or r.observed_at.astimezone(IST).hour == hour


def _summary(readings: Sequence[Reading]) -> Dict[str, Any]:
    ratios = [r.speed_ratio for r in readings]
    mean = sum(ratios) / len(ratios)
    return {"readings": len(ratios), "mean_speed_ratio": round(mean, 3), "min_speed_ratio": round(min(ratios), 3),
            "max_speed_ratio": round(max(ratios), 3), "first_observed_at": readings[0].observed_at.isoformat(),
            "last_observed_at": readings[-1].observed_at.isoformat()}


def _summary_line(name: str, s: Dict[str, Any]) -> str:
    level = LEVEL_WORDS[congestion_level(s["mean_speed_ratio"])]
    lo, hi = pct(s["min_speed_ratio"]), pct(s["max_speed_ratio"])
    spread = f"ranging from {lo}% to {hi}%" if lo != hi else f"every reading at {lo}%"
    return (f"{name}: average {pct(s['mean_speed_ratio'])}% of free-flow speed ({level}) over {s['readings']} "
            f"readings, {spread}; observed between "
            f"{ist(datetime.fromisoformat(s['first_observed_at']))} and {ist(datetime.fromisoformat(s['last_observed_at']))}.")


def history_summary(tf: TrafficFacts, places: Sequence[Place], w: HistoryWindow) -> FactsAnswer:
    start, end = _window_bounds(tf, w)
    head = (f"Historical traffic for {w.label} (collected TomTom readings; past observations, not current "
            "traffic and not a prediction):")
    allow = tf.limits + [w.label, str(MIN_HISTORY_READINGS)]
    lines, sources = [head], []

    def summarise(code: str) -> Optional[Dict[str, Any]]:
        rs = [r for r in tf.readings_between(code, start, end) if _in_hour(r, w.hour)]
        return _summary(rs) if len(rs) >= MIN_HISTORY_READINGS else None

    if not places:
        rows = [(code, s) for code in MONITORED_POINTS if (s := summarise(code))]
        if not rows:
            return FactsAnswer([f"There are not enough collected traffic readings for {w.label} to report "
                                "(the collector may not have run then). I won't fill the gap with estimates."],
                               no_data=True, allow=allow, refusal_code="no_historical_data")
        rows.sort(key=lambda x: x[1]["mean_speed_ratio"])
        lines.append("Most congested on average:")
        for code, s in rows[:3]:
            lines.append(f"- {_summary_line(MONITORED_POINTS[code][0], s)}")
            sources.append({"kind": "historical_observation", "provider": "TomTom Traffic Flow (collected)",
                            "label": f"{MONITORED_POINTS[code][0]}, {w.label}", "observed_at": s["last_observed_at"], **s})
        lines.append(f"{len(rows)} of {len(MONITORED_POINTS)} monitored points had at least {MIN_HISTORY_READINGS} "
                     "readings in this window.")
        return FactsAnswer(lines, sources, allow=allow + [str(len(rows))])

    found = 0
    for place in places[:MAX_LIVE_CALLS]:
        if not place.monitored:
            lines.append(f"- {place.name}: Bengaluru Pulse has no monitored traffic point here, so there is no history.")
            continue
        s = summarise(place.codes[0])
        if not s:
            lines.append(f"- {place.name}: fewer than {MIN_HISTORY_READINGS} collected readings in this window, "
                         "so there is nothing reliable to report.")
            continue
        found += 1
        point = MONITORED_POINTS[place.codes[0]][0]
        lines.append(f"- {_summary_line(f'{place.name} ({point})', s)}")
        sources.append({"kind": "historical_observation", "provider": "TomTom Traffic Flow (collected)",
                        "label": f"{point}, {w.label}", "observed_at": s["last_observed_at"], **s})
    if found:
        lines.append(COVERAGE)
    return FactsAnswer(lines, sources, no_data=found == 0, allow=allow, refusal_code="no_historical_data")


# --------------------------------------------------------------------------- trend

def _trend_for(tf: TrafficFacts, latest: Reading) -> Optional[Tuple[Reading, int]]:
    """(earliest reading in the trend window, number of readings) or None."""

    start = latest.observed_at - timedelta(hours=TREND_HOURS)
    end = latest.observed_at - timedelta(minutes=TREND_MIN_GAP_MINUTES)
    earlier = tf.readings_between(latest.code, start, end)
    return (earlier[0], len(earlier) + 1) if earlier else None


def _trend_words(delta: int) -> str:
    if abs(delta) < STEADY_POINTS:
        return "held roughly steady"
    return "increased" if delta < 0 else "eased"


def trend(tf: TrafficFacts, places: Sequence[Place]) -> FactsAnswer:
    footer = "This compares observed readings only; it is not a projection of what happens next."
    allow = tf.limits + [str(TREND_MIN_GAP_MINUTES), str(STEADY_POINTS)]
    if not places:
        rows = []
        for r in _current_collected(tf):
            if r.freshness != "current":
                continue
            t = _trend_for(tf, r)
            if t:
                rows.append((r, t[0], pct(r.speed_ratio) - pct(t[0].speed_ratio)))
        if not rows:
            return FactsAnswer(["There are not enough recent TomTom readings to describe a traffic trend right now: "
                                f"a trend needs a current reading and an earlier one from the last {TREND_HOURS} hours."],
                               no_data=True, allow=allow)
        worse = sorted([x for x in rows if x[2] <= -STEADY_POINTS], key=lambda x: x[2])
        eased = [x for x in rows if x[2] >= STEADY_POINTS]
        lines = [f"Traffic trend over the last {TREND_HOURS} hours at monitored points (collected TomTom readings):",
                 f"- Congestion increased at {len(worse)}, eased at {len(eased)} and held roughly steady at "
                 f"{len(rows) - len(worse) - len(eased)} of {len(rows)} points with enough readings."]
        sources = []
        for r, e, d in worse[:3]:
            lines.append(f"- {r.point}: from {pct(e.speed_ratio)}% of free-flow speed at {ist(e.observed_at)} to "
                         f"{pct(r.speed_ratio)}% at {ist(r.observed_at)}.")
            sources.append({**tf.source(r), "earlier_observed_at": e.observed_at.isoformat(),
                            "earlier_speed_ratio": round(e.speed_ratio, 3)})
        lines.append(footer)
        return FactsAnswer(lines, sources, allow=allow + [str(len(rows)), str(len(worse)), str(len(eased)),
                                                          str(len(rows) - len(worse) - len(eased))])

    lines, sources = [f"Traffic trend (TomTom readings over the last {TREND_HOURS} hours):"], []
    lookups = [tf.lookup(p) for p in places[:MAX_LIVE_CALLS]]
    found = 0
    for lk in lookups:
        if lk.reading is None:
            lines.append(f"- {_missing_line(lk)}")
            continue
        if lk.reading.freshness != "current":
            lines.append(f"- {lk.place.name}: no current reading, so no trend can be given. {tf.describe(lk.reading)}")
            sources.append(tf.source(lk.reading, lk.place))
            continue
        t = _trend_for(tf, lk.reading)
        if not t:
            lines.append(f"- {tf.describe(lk.reading)} There is no earlier reading from the last {TREND_HOURS} "
                         "hours to compare with, so no trend can be given.")
            sources.append(tf.source(lk.reading, lk.place))
            continue
        found += 1
        e, n = t
        d = pct(lk.reading.speed_ratio) - pct(e.speed_ratio)
        lines.append(f"- {lk.place.name}: congestion has {_trend_words(d)}. Speed went from {pct(e.speed_ratio)}% of "
                     f"free-flow at {ist(e.observed_at)} to {pct(lk.reading.speed_ratio)}% at "
                     f"{ist(lk.reading.observed_at)} ({n} readings).")
        sources.append({**tf.source(lk.reading, lk.place), "earlier_observed_at": e.observed_at.isoformat(),
                        "earlier_speed_ratio": round(e.speed_ratio, 3), "readings": n})
    if found:
        lines.append(footer)
    return FactsAnswer(lines, sources, no_data=not sources, allow=allow + _reasons(lookups))


# --------------------------------------------------------------------------- prediction

def prediction(tf: TrafficFacts, places: Sequence[Place], include_current: bool) -> Tuple[Optional[FactsAnswer], FactsAnswer]:
    """(forecast answer or None, current-observation context). A forecast is served only by an active model."""

    from forecasting.predictor import forecast_lookup

    lookup_fn = None
    try:
        lookup_fn = forecast_lookup()
    except Exception:  # registry unavailable: no forecast, said plainly
        logger.warning("forecast registry lookup failed", exc_info=True)
    monitored = [p for p in places if p.monitored]
    context = FactsAnswer([], allow=tf.limits)
    if include_current:
        for place in monitored[:2]:
            lk = tf.lookup(place, allow_live=False)
            if lk.reading:
                context.lines.append(f"For reference, the latest observation (not a prediction): {tf.describe(lk.reading)}")
                context.sources.append(tf.source(lk.reading, place))
    if lookup_fn is not None and monitored:
        lines, sources = ["ML prediction (Bengaluru Pulse segment model; a model output, not an observation):"], []
        for place in monitored[:2]:
            seg = tf.segment_id(place.codes[0])
            result = None
            if seg is not None:
                try:
                    result = lookup_fn(seg, tf.now + timedelta(minutes=60))
                except Exception:
                    logger.warning("forecast failed", exc_info=True)
            if not result:
                lines.append(f"- {place.name}: no prediction (not enough recent observations at this point).")
                continue
            target = datetime.fromisoformat(result["target_time"])
            ratio = result["predicted_speed_ratio"]
            mae = (f"; its test error (MAE) on held-out data was {result['test_mae']} in speed ratio"
                   if result.get("test_mae") is not None else "")
            lines.append(f"- {place.name}: predicted {pct(ratio)}% of free-flow speed "
                         f"({LEVEL_WORDS[congestion_level(ratio)]}) for {ist(target)}, horizon {result['horizon']}, "
                         f"model {result['model']}{mae}.")
            sources.append({"kind": "ml_prediction", "provider": result["model"], "label": place.name,
                            "target_time": target.isoformat(), "horizon": result["horizon"],
                            "predicted_speed_ratio": ratio, "test_mae": result.get("test_mae"),
                            "basis": result.get("basis")})
        if sources:
            lines.append("How it works: the model was activated only after beating the persistence and "
                         "historical-average baselines on chronologically held-out data; it predicts the speed "
                         "ratio from recent readings, time of day and day of week at this point.")
            return FactsAnswer(lines + context.lines, sources + context.sources, allow=tf.limits), FactsAnswer([])
    return None, context


# --------------------------------------------------------------------------- rain

RAIN_DAYS = 30
RAIN_MIN_MM = 0.1
RAIN_MIN_HOURS = 3
RAIN_MIN_READINGS = 50


def rain_comparison(tf: TrafficFacts) -> Optional[FactsAnswer]:
    """Collected traffic readings in wet hours versus dry hours (observational, not causal).

    An hour is wet when any collected Open-Meteo reading in it reports at least
    RAIN_MIN_MM of precipitation. Reported only with enough wet hours and readings."""

    since = tf.now - timedelta(days=RAIN_DAYS)
    hour = lambda ts: _aware(ts).replace(minute=0, second=0, microsecond=0)  # noqa: E731
    wet_hours, seen_hours = set(), set()
    for ts, mm in tf.session.execute(select(WeatherObservation.observed_at, WeatherObservation.precipitation_mm)
                                     .where(WeatherObservation.observed_at >= since)).all():
        h = hour(ts)
        seen_hours.add(h)
        if mm is not None and mm >= RAIN_MIN_MM:
            wet_hours.add(h)
    if len(wet_hours) < RAIN_MIN_HOURS:
        return None
    wet, dry = [], []
    for ts, ratio in tf.session.execute(select(TrafficObservation.observed_at, TrafficObservation.speed_ratio)
                                        .where(TrafficObservation.observed_at >= since)).all():
        h = hour(ts)
        if h in wet_hours:
            wet.append(ratio)
        elif h in seen_hours:
            dry.append(ratio)
    if len(wet) < RAIN_MIN_READINGS or len(dry) < RAIN_MIN_READINGS:
        return None
    mw, md = sum(wet) / len(wet), sum(dry) / len(dry)
    lines = [
        f"Historical (collected readings, last {RAIN_DAYS} days): monitored points averaged {pct(mw)}% of free-flow "
        f"speed in hours with rain ({len(wet)} readings over {len(wet_hours)} hours) and {pct(md)}% in dry hours "
        f"({len(dry)} readings).",
        "This is an observed difference, not a measured effect of rain: time of day, day of week and incidents are "
        "not controlled for.",
    ]
    return FactsAnswer(lines, [{"kind": "historical_observation", "provider": "TomTom Traffic Flow + Open-Meteo (collected)",
                                "label": f"wet vs dry hours, last {RAIN_DAYS} days", "wet_readings": len(wet),
                                "dry_readings": len(dry), "wet_hours": len(wet_hours), "days": RAIN_DAYS,
                                "mean_speed_ratio_wet": round(mw, 3), "mean_speed_ratio_dry": round(md, 3)}])
