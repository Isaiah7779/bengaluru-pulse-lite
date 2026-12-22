"""Deterministic intent routing for the assistant (no model, no score).

The assistant used to send every in-scope question to documentation retrieval, so
"How's traffic in Whitefield?" was answered with route-comparison passages. This
module decides which source a question needs:

* LIVE_TRAFFIC        latest TomTom flow reading at the place's monitored point(s)
* HISTORICAL_TRAFFIC  collected readings over a past window ("yesterday", "usually at 6 pm")
* TRAFFIC_TREND       observed change over the last readings ("is it getting worse?")
* TRAFFIC_PREDICTION  an *active*, evaluated forecasting model (or an honest "unavailable")
* LOCATION_COMPARISON readings for two or more places, or a ranking of monitored points
* WEATHER_IMPACT      current Open-Meteo conditions plus what the documentation says
* KNOWLEDGE_QUERY     the existing documentation retrieval pipeline (default)

Place names map only to the fixed TomTom monitored points (traffic/segments.py). A
place without a monitored point is reported as not monitored; it is never silently
replaced by a nearby point.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from assistant.scope import tokenise
from traffic.segments import MONITORED_POINTS

LIVE_TRAFFIC = "live_traffic"
HISTORICAL_TRAFFIC = "historical_traffic"
TRAFFIC_TREND = "traffic_trend"
TRAFFIC_PREDICTION = "traffic_prediction"
LOCATION_COMPARISON = "location_comparison"
WEATHER_IMPACT = "weather_impact"
KNOWLEDGE_QUERY = "knowledge_query"

# area phrase (tokenised, lower case) -> display name, monitored point codes (best first)
AREAS: Dict[str, Tuple[str, Tuple[str, ...]]] = {
    "whitefield": ("Whitefield", ("whitefield_itpl",)),
    "itpl": ("Whitefield", ("whitefield_itpl",)),
    "indiranagar": ("Indiranagar", ("indiranagar_100ft",)),
    "indira nagar": ("Indiranagar", ("indiranagar_100ft",)),
    "marathahalli": ("Marathahalli", ("marathahalli_bridge",)),
    "electronic city": ("Electronic City", ("electronic_city",)),
    "electronics city": ("Electronic City", ("electronic_city",)),
    "silk board": ("Silk Board", ("silk_board",)),
    "hebbal": ("Hebbal", ("hebbal_flyover",)),
    "kr puram": ("KR Puram", ("kr_puram",)),
    "k r puram": ("KR Puram", ("kr_puram",)),
    "bellandur": ("Bellandur", ("orr_bellandur",)),
    "kadubeesanahalli": ("Kadubeesanahalli", ("orr_kadubeesanahalli",)),
    "hennur": ("Hennur", ("orr_hennur",)),
    "nagawara": ("Nagawara", ("orr_nagawara",)),
    "tin factory": ("Tin Factory", ("tin_factory",)),
    "old airport road": ("Old Airport Road", ("old_airport_rd_hal",)),
    "hal": ("Old Airport Road (HAL)", ("old_airport_rd_hal",)),
    "domlur": ("Domlur", ("domlur_flyover",)),
    "mg road": ("MG Road", ("mg_road",)),
    "bommanahalli": ("Bommanahalli", ("hosur_rd_bommanahalli",)),
    "hosur road": ("Hosur Road", ("hosur_rd_bommanahalli",)),
    "bannerghatta road": ("Bannerghatta Road", ("bannerghatta_rd",)),
    "jayadeva": ("Bannerghatta Road (Jayadeva)", ("bannerghatta_rd",)),
    "sarjapur road": ("Sarjapur Road", ("sarjapur_rd",)),
    "sarjapur": ("Sarjapur Road", ("sarjapur_rd",)),
    "yeshwanthpur": ("Yeshwanthpur", ("tumkur_rd_yeshwanthpur",)),
    "yeshwantpur": ("Yeshwanthpur", ("tumkur_rd_yeshwanthpur",)),
    "tumkur road": ("Tumkur Road", ("tumkur_rd_yeshwanthpur",)),
    "goraguntepalya": ("Goraguntepalya", ("goraguntepalya",)),
    "mysore road": ("Mysore Road", ("mysore_rd",)),
    "kanakapura road": ("Kanakapura Road", ("kanakapura_rd",)),
    "yelahanka": ("Yelahanka", ("bellary_rd_yelahanka",)),
    "bellary road": ("Bellary Road", ("bellary_rd_yelahanka",)),
    "magadi road": ("Magadi Road", ("magadi_rd",)),
    "vijayanagar": ("Vijayanagar", ("magadi_rd",)),
    "richmond circle": ("Richmond Circle", ("richmond_circle",)),
    "koramangala": ("Koramangala", ("koramangala_sony",)),
    "outer ring road": ("Outer Ring Road", ("marathahalli_bridge", "orr_bellandur", "orr_kadubeesanahalli",
                                            "orr_hennur", "orr_nagawara")),
    "orr": ("Outer Ring Road", ("marathahalli_bridge", "orr_bellandur", "orr_kadubeesanahalli",
                                "orr_hennur", "orr_nagawara")),
}

# Recognised Bengaluru places with no monitored point: answered as "not monitored".
UNMONITORED: Dict[str, str] = {
    "hsr layout": "HSR Layout", "hsr": "HSR Layout", "jayanagar": "Jayanagar", "majestic": "Majestic",
    "jp nagar": "JP Nagar", "btm layout": "BTM Layout", "btm": "BTM Layout", "malleshwaram": "Malleshwaram",
    "rajajinagar": "Rajajinagar", "banashankari": "Banashankari", "airport": "the airport", "kia": "the airport",
    "devanahalli": "Devanahalli", "hoodi": "Hoodi", "brookefield": "Brookefield", "frazer town": "Frazer Town",
}

assert all(c in MONITORED_POINTS for _, codes in AREAS.values() for c in codes)

_PHRASES = sorted(
    [(tuple(p.split()), p, True) for p in AREAS] + [(tuple(p.split()), p, False) for p in UNMONITORED],
    key=lambda x: -len(x[0]),
)


@dataclass(frozen=True)
class Place:
    name: str
    codes: Tuple[str, ...]  # empty when Pulse has no monitored point there

    @property
    def monitored(self) -> bool:
        return bool(self.codes)


@dataclass(frozen=True)
class Intent:
    kind: str
    places: Tuple[Place, ...] = field(default_factory=tuple)
    rule: str = ""  # which rule decided (logged as the guard reason)
    window: Optional["HistoryWindow"] = None  # HISTORICAL_TRAFFIC only


@dataclass(frozen=True)
class HistoryWindow:
    """A past window of collected readings. Days are counted back from now; `yesterday`
    means the previous calendar day in IST; `hour` (0-23, IST) keeps readings in that hour."""

    days: int = 7
    yesterday: bool = False
    hour: Optional[int] = None
    label: str = "the last 7 days"


def find_places(question: str) -> List[Place]:
    """Places in question order, longest phrase first, de-duplicated by display name."""

    tokens = tokenise(question)
    used = [False] * len(tokens)
    found: List[Tuple[int, Place]] = []
    for pattern, phrase, monitored in _PHRASES:
        n = len(pattern)
        for i in range(len(tokens) - n + 1):
            if tuple(tokens[i:i + n]) != pattern or any(used[i:i + n]):
                continue
            used[i:i + n] = [True] * n
            place = Place(*AREAS[phrase]) if monitored else Place(UNMONITORED[phrase], ())
            found.append((i, place))
    out, seen = [], set()
    for _, place in sorted(found, key=lambda x: x[0]):
        if place.name not in seen:
            seen.add(place.name)
            out.append(place)
    return out


def _rx(*patterns: str) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns))


_TRAFFIC = _rx(r"\btraffic\b", r"\bcongest(ion|ed)\b", r"\bjam(s|med)?\b", r"\bgridlock\b", r"\bbusy\b",
               r"\bbusier\b", r"\bcongested\b", r"\bstandstill\b", r"\bcrawling\b", r"\bchoked\b",
               r"\bslow(er)?\b", r"\bspeed\b", r"\btrafic\b", r"\bconjestion\b")
_WEATHER = _rx(r"\brain(s|y|ing|fall)?\b", r"\bweather\b", r"\bmonsoon\b", r"\bdrizzle\b", r"\bstorms?\b",
               r"\bwet\b", r"\bshowers?\b", r"\bthunderstorms?\b")
_EFFECT = _rx(r"\baffect(s|ed|ing)?\b", r"\bimpact(s|ed)?\b", r"\beffect(s)?\b", r"\binfluence(s)?\b",
              r"\bincrease(s)?\b", r"\bworse\b", r"\bslow(s|er)? (down)?\b", r"\bchange(s)?\b", r"\bmake(s)?\b",
              r"\bcause(s)?\b", r"\bduring\b", r"\bwhen it\b", r"\bin (the )?rain\b")
_COMPARE = _rx(r"\bcompare\b", r"\bcomparison\b", r"\bversus\b", r"\bvs\b", r"\bdifference between\b",
               r"\b(higher|more|less|lower|worse|better|heavier|lighter|busier)\b.{0,30}\b(than|or)\b",
               r"\bwhich (one|is|has|of)\b")
_RANKING = _rx(r"\bwhich (area|areas|place|places|location|locations|part|parts|junction|junctions|point|points|"
               r"road|roads|corridor|corridors|spot|spots)\b",
               r"\b(most|least) (congested|busy|jammed)\b", r"\bwhere is (the )?(traffic|congestion) (worst|heaviest)\b",
               r"\b(worst|heaviest) (traffic|congestion)\b")
# Questions about how something works are documentation questions, even if they name a place.
_KNOWLEDGE = _rx(r"\bhow (does|do|did|are|is) .{0,60}\b(work|works|measured|calculated|computed|collected|"
                 r"classified|decided|verified|chosen|trained|evaluated|detected|scored|labelled|labeled)\b",
                 r"\b(explain|describe|define|definition|meaning)\b", r"\bwhat (is|are|does) (a |an |the )?"
                 r"(shortcut|longcut|model|random forest|rf|speed ratio|free flow|monitored|reference route|"
                 r"classification|forecast|stale)", r"\bwhy (is|are|does|do|did)\b", r"\bhow (accurate|reliable)\b",
                 r"\bour (traffic )?(prediction|forecast(ing)?) model\b", r"\b(random forest|v1 model|the model)\b",
                 r"\bhow often\b", r"\bwhere (does|do) .{0,60}\bcome from\b", r"\bever\b")
_LIVE = _rx(r"\bhow ?'?s (the )?(traffic|congestion)\b", r"\bhow is (the )?(traffic|congestion)\b",
            r"\b(traffic|congestion) (like|situation|status|condition|conditions|update|now|right now|today|currently)\b",
            r"\b(currently|right now|at the moment|at present)\b",
            r"\b(current|live) (traffic|congestion|conditions|situation|status)\b",
            r"\bis (there )?(any )?(traffic|congestion|a jam|jam)\b", r"\bis (the )?(traffic|it|road) (heavy|bad|light|"
            r"moving|ok|okay|clear|busy|jammed|congested|slow)\b", r"\bhow (busy|bad|heavy|congested|jammed) is\b",
            r"\bany (traffic|jam|jams|congestion)\b")
_PREDICT = _rx(r"\bpredict(ed|ion|ions)?\b", r"\bforecast(s|ed)?\b", r"\bwill (the )?(traffic|congestion|it|roads?)\b",
               r"\btomorrow\b", r"\btonight\b", r"\blater (today|tonight)\b", r"\bnext (hour|week|monday|tuesday|"
               r"wednesday|thursday|friday|saturday|sunday)\b", r"\bin (an|one|two|\d+) hours?\b")


_HISTORY = _rx(r"\byesterday\b", r"\blast (week|month|few days|\d+ days)\b", r"\bpast (week|month|few days|\d+ days)\b",
               r"\b(this|over the) (week|past week)\b", r"\busually\b", r"\btypically\b", r"\bnormally\b",
               r"\bon average\b", r"\baverage\b", r"\bhistoric(al|ally)?\b", r"\bin general\b", r"\bwas (the )?traffic\b",
               r"\bhow (was|were|has)\b", r"\bhas (the )?(traffic|congestion) been\b")
_TREND = _rx(r"\bgetting (worse|better|heavier|lighter|busier|bad|clear(er)?)\b", r"\b(improving|worsening)\b",
             r"\btrend(s|ing)?\b", r"\bbuilding up\b", r"\b(clearing|easing) (up|off)?\b",
             r"\b(increasing|decreasing|rising|falling)\b", r"\bin the last (hour|two hours|2 hours|few hours)\b",
             r"\bover the (last|past) (hour|two hours|2 hours|few hours)\b")
# "How does X work / how is X calculated / explain": a documentation question even with history or trend words.
_HOWTO = _rx(r"\bhow (does|do|did|are|is) .{0,60}\b(work|works|measured|calculated|computed|collected|classified|"
             r"decided|verified|chosen|trained|evaluated|detected|scored|labelled|labeled)\b",
             r"\b(explain|describe|define|definition|meaning)\b")
_HOUR = re.compile(r"\b(?:at|around|by)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b|\b(\d{1,2})\s*(am|pm)\b")


def history_window(text: str) -> HistoryWindow:
    hour = None
    m = _HOUR.search(text)
    if m:
        h = int(m.group(1) or m.group(4))
        ampm = m.group(3) or m.group(5)
        if ampm == "pm" and h < 12:
            h += 12
        elif ampm == "am" and h == 12:
            h = 0
        if 0 <= h <= 23 and (ampm or m.group(1)):
            hour = h
    at = f" around {hour:02d}:00 IST" if hour is not None else ""
    if re.search(r"\byesterday\b", text):
        return HistoryWindow(1, True, hour, "yesterday" + at)
    n = re.search(r"\b(?:last|past) (\d+) days\b", text)
    if n:
        days = max(1, min(int(n.group(1)), 30))
        return HistoryWindow(days, False, hour, f"the last {days} days" + at)
    if re.search(r"\b(last|past) month\b", text):
        return HistoryWindow(30, False, hour, "the last 30 days" + at)
    return HistoryWindow(7, False, hour, "the last 7 days" + at)


# Bengaluru Pulse's own model names. The scope vocabulary is frozen until the held-out v2
# evaluation (docs/v3/SCOPE_CHECK.md §10), so these are recognised here, and only lift a
# `scope_unclear` decision (never `out_of_scope`) in assistant/answer.py.
_PULSE_SUBJECT = re.compile(r"\b(random forest|randomforest|rf model|v1 model)\b")


def names_pulse_subject(question: str) -> bool:
    return bool(_PULSE_SUBJECT.search(_norm(question)))


def _norm(question: str) -> str:
    return re.sub(r"\s+", " ", question.lower().replace("’", "'")).strip()


def detect(question: str, prediction_flagged: bool = False) -> Intent:
    """Pick the source a question needs. `prediction_flagged`: the safety rules saw a forecast request."""

    text = _norm(question)
    places = tuple(find_places(question))
    traffic = bool(_TRAFFIC.search(text))

    if prediction_flagged:
        return Intent(TRAFFIC_PREDICTION, places, "safety_prediction")
    howto = bool(_HOWTO.search(text))
    if len(places) >= 2 and (_COMPARE.search(text) or traffic):
        return Intent(LOCATION_COMPARISON, places, "two_places")
    if _WEATHER.search(text) and (traffic or _EFFECT.search(text)) and not places:
        return Intent(WEATHER_IMPACT, (), "weather_effect")
    if places and traffic and re.search(r"\bwhy (is|are)\b", text):
        return Intent(LIVE_TRAFFIC, places, "why_place")  # answered with observations; causes are not inferred
    if (traffic or "congested" in text) and _HISTORY.search(text) and not howto:
        return Intent(HISTORICAL_TRAFFIC, places, "history_cue", history_window(text))
    if (traffic or "congested" in text) and _TREND.search(text) and not howto:
        return Intent(TRAFFIC_TREND, places, "trend_cue")
    if not places and _RANKING.search(text) and (traffic or "congested" in text):
        return Intent(LOCATION_COMPARISON, (), "ranking")
    if _KNOWLEDGE.search(text):
        return Intent(KNOWLEDGE_QUERY, places, "knowledge_cue")
    if places and _PREDICT.search(text) and traffic:
        return Intent(TRAFFIC_PREDICTION, places, "prediction_cue")
    if places and (traffic or _LIVE.search(text)):
        return Intent(LIVE_TRAFFIC, places, "place_traffic")
    if not places and traffic and _LIVE.search(text):
        return Intent(LIVE_TRAFFIC, (), "citywide_live")
    return Intent(KNOWLEDGE_QUERY, places, "default")
