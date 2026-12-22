"""Intent routing and the facts lane of the assistant (assistant/intent.py, assistant/facts.py).

Traffic readings here are seeded into the test database or returned by a fake provider
to exercise the code paths offline. They are test fixtures, not evidence that the live
TomTom integration works; that is verified against the deployed API.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from assistant import answer, facts, intent
from assistant.ingest import load_snapshot
from core.settings import get_settings
from db.models import Incident, ModelVersion, TrafficObservation, WeatherObservation
from db.session import session_scope
from providers.tomtom import FlowReading, ProviderError
from traffic.ingest import ensure_segments

# Fixed for the whole module: readings are seeded relative to NOW and TrafficFacts is
# evaluated at NOW, so "N min ago" does not drift while a long suite runs.
NOW = datetime.now(timezone.utc)
DOC_LEAD = "From the Bengaluru Pulse documentation:"


@pytest.fixture
def corpus():
    with session_scope() as s:
        load_snapshot(s)


def seed(code: str, speed: float, free: float, minutes_ago: float, when: datetime = None) -> None:
    with session_scope() as s:
        seg = {x.code: x for x in ensure_segments(s)}[code]
        at = (when or NOW - timedelta(minutes=minutes_ago)).astimezone(timezone.utc)  # stored in UTC, as the collector does
        s.add(TrafficObservation(segment_id=seg.id, observed_at=at,
                                 source="tomtom", current_speed_kmph=speed, free_flow_speed_kmph=free,
                                 speed_ratio=speed / free))


class FakeTomTom:
    """Stands in for TomTomProvider in unit tests (no network, no key)."""

    def __init__(self, speed=None, free=40.0, error=None):
        self.speed, self.free, self.error, self.calls = speed, free, error, []

    @property
    def configured(self):
        return True

    async def flow_segment(self, lat, lon, *, purpose="interactive", background=False):
        self.calls.append((lat, lon, purpose))
        if self.error:
            raise ProviderError(self.error)
        return FlowReading(self.speed, self.free, None, None, 0.9, False, "FRC2", None, datetime.now(timezone.utc))


class FakeWeather:
    def __init__(self, value):
        self.value = value

    async def current(self, lat, lon):
        return self.value


def ask(q, tomtom=None, weather=None):
    with session_scope() as s:
        tf = facts.TrafficFacts(s, get_settings(), tomtom=tomtom, now=NOW)
        return answer.ask(s, q, settings=get_settings(), traffic=tf, weather_service=weather)


# --------------------------------------------------------------------------- intent rules

@pytest.mark.parametrize("q,kind,places", [
    ("How's traffic in Whitefield?", intent.LIVE_TRAFFIC, ["Whitefield"]),
    ("What's the current traffic situation in Indiranagar?", intent.LIVE_TRAFFIC, ["Indiranagar"]),
    ("Is traffic heavy near Marathahalli?", intent.LIVE_TRAFFIC, ["Marathahalli"]),
    ("Compare traffic in Whitefield and Indiranagar.", intent.LOCATION_COMPARISON, ["Whitefield", "Indiranagar"]),
    ("Compare Whitefield and Electronic City.", intent.LOCATION_COMPARISON, ["Whitefield", "Electronic City"]),
    ("Which area has higher congestion?", intent.LOCATION_COMPARISON, []),
    ("How does rain affect traffic?", intent.WEATHER_IMPACT, []),
    ("Does weather increase congestion?", intent.WEATHER_IMPACT, []),
    ("How does our traffic prediction model work?", intent.KNOWLEDGE_QUERY, []),
    ("Explain shortcut and longcut classification.", intent.KNOWLEDGE_QUERY, []),
    ("Explain how our Random Forest model works.", intent.KNOWLEDGE_QUERY, []),
    ("What is shortcut and longcut classification?", intent.KNOWLEDGE_QUERY, []),
    ("Where does the live traffic data come from?", intent.KNOWLEDGE_QUERY, []),
    ("How often is traffic flow collected?", intent.KNOWLEDGE_QUERY, []),
    ("Has Pulse ever found a real shortcut on live traffic?", intent.KNOWLEDGE_QUERY, []),
])
def test_intent_rules(q, kind, places):
    it = intent.detect(q)
    assert it.kind == kind, it
    assert [p.name for p in it.places] == places


def test_prediction_flag_from_safety_wins():
    assert intent.detect("Predict congestion in Indiranagar.", prediction_flagged=True).kind == intent.TRAFFIC_PREDICTION


def test_places_map_only_to_monitored_points():
    (wf,) = intent.find_places("traffic in whitefield")
    assert wf.codes == ("whitefield_itpl",)
    (hsr,) = intent.find_places("traffic near HSR Layout")
    assert not hsr.monitored


# --------------------------------------------------------------------------- live traffic

def test_live_traffic_quotes_the_collected_reading_not_documentation(corpus):
    seed("whitefield_itpl", 20, 41, minutes_ago=12)
    r = ask("How's traffic in Whitefield?")
    assert r.intent == intent.LIVE_TRAFFIC and not r.refused and r.composer == "facts"
    assert DOC_LEAD not in r.answer and r.citations == []
    assert "ITPL Main Road, Whitefield" in r.answer and "20 km/h" in r.answer and "41 km/h" in r.answer
    assert "49% of free-flow" in r.answer and "12 min ago" in r.answer and "IST" in r.answer
    assert "heavy traffic" in r.answer and "not every street" in r.answer
    (src,) = r.data_sources
    assert src["kind"] == "live_observation" and src["provider"] == "TomTom Traffic Flow"
    assert src["retrieval"] == "collected by Bengaluru Pulse" and src["congestion"] == "HEAVY"


def test_stale_reading_triggers_one_live_tomtom_request():
    seed("indiranagar_100ft", 30, 40, minutes_ago=75)
    tt = FakeTomTom(speed=12, free=40)
    r = ask("What's the current traffic situation in Indiranagar?", tomtom=tt)
    assert len(tt.calls) == 1 and tt.calls[0][2] == "assistant"
    assert "live TomTom request" in r.answer and "12 km/h" in r.answer and "severe traffic" in r.answer
    assert r.data_sources[0]["retrieval"] == "on-demand request"


def test_no_reading_and_no_tomtom_key_says_unavailable_without_substitution(corpus):
    r = ask("How's traffic in Whitefield?")  # tests run with TOMTOM_API_KEY=""
    assert r.refused and r.refusal_code == "no_live_data" and r.intent == intent.LIVE_TRAFFIC
    assert "currently unavailable" in r.answer and "TomTom is not configured" in r.answer
    assert DOC_LEAD not in r.answer and r.citations == [] and r.data_sources == []


def test_old_reading_is_not_presented_as_current():
    seed("marathahalli_bridge", 35, 40, minutes_ago=300)
    r = ask("Is traffic heavy near Marathahalli?", tomtom=FakeTomTom(error="TomTom flow timed out"))
    assert r.refused and r.refusal_code == "no_live_data"
    assert "live TomTom request failed (TomTom flow timed out)" in r.answer
    assert "too old to describe current traffic" in r.answer and "35 km/h" not in r.answer


def test_unmonitored_place_is_refused_as_no_live_data():
    r = ask("Traffic on some small lane in Jayanagar 4th Block?")
    assert r.refused and r.refusal_code == "no_live_data" and "no monitored traffic point" in r.answer


def test_incidents_near_the_point_are_included_with_time():
    seed("silk_board", 20, 40, minutes_ago=5)
    with session_scope() as s:
        s.add(Incident(source="tomtom", external_id="t1", category="road_works", lat=12.918, lon=77.623,
                       status="published", active=True, last_seen_at=NOW - timedelta(minutes=3)))
        s.add(Incident(source="community", external_id="c1", category="accident", lat=12.918, lon=77.623,
                       status="pending", active=True))  # unmoderated: never mentioned
    r = ask("Is there any incident near Silk Board right now?")
    assert "1 active within 2.5 km" in r.answer and "road works" in r.answer and "last seen" in r.answer
    assert "accident" not in r.answer


# --------------------------------------------------------------------------- comparison

def test_comparison_of_two_places(corpus):
    seed("whitefield_itpl", 18, 41, minutes_ago=10)
    seed("electronic_city", 36, 45, minutes_ago=8)
    r = ask("Compare Whitefield and Electronic City.")
    assert r.intent == intent.LOCATION_COMPARISON and not r.refused
    assert "Comparison: Whitefield is more congested right now (44% of free-flow speed against 80% at Electronic City)" in r.answer
    assert "Historical (collected readings, not current traffic and not a forecast):" in r.answer
    assert {d["kind"] for d in r.data_sources} == {"live_observation", "historical_observation"}


def test_comparison_needs_both_readings():
    seed("whitefield_itpl", 18, 41, minutes_ago=10)
    r = ask("Compare traffic in Whitefield and Indiranagar.")
    assert "not possible right now" in r.answer and "Indiranagar: live traffic data is currently unavailable" in r.answer


def test_ranking_uses_monitored_points_only():
    seed("silk_board", 10, 40, minutes_ago=5)
    seed("hebbal_flyover", 30, 40, minutes_ago=5)
    seed("mg_road", 38, 40, minutes_ago=5)
    seed("kr_puram", 20, 40, minutes_ago=5)
    r = ask("Which area has higher congestion?")
    assert r.intent == intent.LOCATION_COMPARISON and not r.refused
    first = r.answer.split("Most congested in the latest readings:")[1].splitlines()[1]
    assert first.startswith("- Silk Board Junction") and "4 of 26 points" in r.answer
    least = r.answer.split("Least congested in the latest readings:")[1].splitlines()[1:-1]
    assert [l.split(":")[0] for l in least] == ["- MG Road (Trinity)"]  # top-3 points are not repeated


def test_ranking_without_readings_is_unavailable():
    r = ask("Which area has higher congestion?")
    assert r.refused and r.refusal_code == "no_live_data" and "currently unavailable" in r.answer


# --------------------------------------------------------------------------- prediction

def test_prediction_without_active_model_is_honest_and_labels_the_observation():
    seed("indiranagar_100ft", 25, 40, minutes_ago=10)
    r = ask("Predict congestion in Indiranagar.")
    assert r.refused and r.refusal_code == "prediction_unavailable" and r.intent == intent.TRAFFIC_PREDICTION
    assert "Random Forest" in r.answer and "not a forecast" in r.answer
    assert "latest observation (not a prediction)" in r.answer and "25 km/h" in r.answer
    assert r.citations == [] and r.data_sources[0]["kind"] == "live_observation"


def test_prediction_is_served_only_by_an_active_model(monkeypatch):
    seed("whitefield_itpl", 25, 40, minutes_ago=10)

    def fake_lookup():
        def predict(segment_id, target):
            return {"segment_id": segment_id, "target_time": target.isoformat(), "horizon": "60min",
                    "predicted_speed_ratio": 0.55, "model": "segment-speed-ratio@3", "test_mae": 0.071}
        return predict

    import forecasting.predictor as predictor
    monkeypatch.setattr(predictor, "forecast_lookup", fake_lookup)
    r = ask("Predict congestion in Whitefield.")
    assert not r.refused and r.intent == intent.TRAFFIC_PREDICTION
    assert "ML prediction" in r.answer and "not an observation" in r.answer and "predicted 55% of free-flow speed" in r.answer and "segment-speed-ratio@3" in r.answer
    assert r.data_sources[0]["kind"] == "ml_prediction"


def test_registry_without_active_model_gives_no_forecast():
    with session_scope() as s:
        s.add(ModelVersion(name="segment-speed-ratio", version="1", task="segment_speed_ratio",
                           algorithm="hgb", dataset="collected", status="candidate"))
    r = ask("What will traffic look like in Electronic City?")
    assert r.refused and r.refusal_code == "prediction_unavailable" and "ML prediction" not in r.answer


# --------------------------------------------------------------------------- weather

def test_weather_impact_combines_current_weather_and_documentation(corpus):
    weather = FakeWeather({"kind": "observed", "source": "open-meteo (collected)", "attribution": "Open-Meteo",
                           "area": "Central", "time": NOW.isoformat(), "temperature_c": 23.5,
                           "precipitation_mm": 1.2, "description": "Light rain"})
    r = ask("How does rain affect traffic?", weather=weather)
    assert r.intent == intent.WEATHER_IMPACT and not r.refused
    assert "Current weather near Central (Open-Meteo, open-meteo (collected)" in r.answer and "Light rain" in r.answer
    assert "not added to travel times" in r.answer and r.citations
    assert all("weather" in l.lower() or "rain" in l.lower() or "meteo" in l.lower()
               for l in r.answer.split(DOC_LEAD)[1].splitlines() if l.startswith("- "))


def test_weather_unavailable_is_stated(corpus):
    r = ask("Does weather increase congestion?", weather=FakeWeather(None))
    assert "Current weather data is unavailable right now." in r.answer


def test_rain_comparison_needs_enough_collected_data():
    base = NOW.replace(minute=0, second=0, microsecond=0)
    with session_scope() as s:
        for h in range(6):
            s.add(WeatherObservation(area="central", lat=12.97, lon=77.59, source="open-meteo",
                                     observed_at=base - timedelta(hours=h + 1, minutes=-5),
                                     precipitation_mm=2.0 if h < 3 else 0.0))
    for h in range(6):
        for i in range(20):
            seed("silk_board" if i % 2 else "mg_road", 15 if h < 3 else 30, 40, 0,
                 when=base - timedelta(hours=h + 1) + timedelta(minutes=2 * i))
    with session_scope() as s:
        out = facts.rain_comparison(facts.TrafficFacts(s, get_settings()))
    assert out and "38% of free-flow speed in hours with rain (60 readings over 3 hours)" in out.lines[0]
    assert "75% in dry hours (60 readings)" in out.lines[0] and "not a measured effect" in out.lines[1]


# --------------------------------------------------------------------------- knowledge (unchanged pipeline)

def test_knowledge_questions_still_use_cited_documentation(corpus):
    r = ask("What is shortcut and longcut classification?")
    assert r.intent == intent.KNOWLEDGE_QUERY and r.composer == "extractive" and r.answer.startswith(DOC_LEAD)
    assert any(c.source_ref == "docs/ROUTING.md" for c in r.citations)
    rf = ask("Explain how our Random Forest model works.")
    assert not rf.refused and any(c.source_ref == "docs/ML_PIPELINE.md" for c in rf.citations)
    assert "same-day" in rf.answer


# --------------------------------------------------------------------------- API

def test_api_returns_intent_and_data_sources(client, user_headers, corpus):
    from api import assistant as api

    api.limiter._attempts.clear()
    assert client.post("/v1/assistant/ask", json={"question": "How's traffic in Whitefield?"}).status_code == 401
    seed("whitefield_itpl", 18, 41, minutes_ago=12)
    body = client.post("/v1/assistant/ask", json={"question": "How's traffic in Whitefield?"}, headers=user_headers).json()
    assert body["intent"] == "live_traffic" and body["composer"] == "facts" and body["citations"] == []
    (src,) = body["data_sources"]
    assert src["kind"] == "live_observation" and src["details"]["current_speed_kmph"] == 18
    assert "key=" not in str(body).lower()


# --------------------------------------------------------------------------- freshness

def test_reading_within_max_age_is_used_without_a_live_request():
    seed("hebbal_flyover", 30, 40, minutes_ago=39)
    tt = FakeTomTom(speed=10, free=40)
    r = ask("How's traffic in Hebbal?", tomtom=tt)
    assert tt.calls == [] and "39 min ago" in r.answer and "30 km/h" in r.answer
    assert r.data_sources[0]["freshness"] == "current" and r.as_of == r.data_sources[0]["observed_at"]


def test_reading_past_max_age_is_refreshed_live():
    seed("hebbal_flyover", 30, 40, minutes_ago=41)
    tt = FakeTomTom(speed=10, free=40)
    r = ask("How's traffic in Hebbal?", tomtom=tt)
    assert len(tt.calls) == 1 and "10 km/h" in r.answer and "30 km/h" not in r.answer


def test_aging_reading_is_labelled_and_never_called_current():
    seed("hebbal_flyover", 30, 40, minutes_ago=60)
    r = ask("How's traffic in Hebbal?", tomtom=FakeTomTom(error="TomTom flow returned HTTP 503"))
    assert not r.refused
    assert "a fresh reading could not be fetched (the live TomTom request failed (TomTom flow returned HTTP 503))" in r.answer
    assert "no current reading. The latest collected TomTom reading is 60 min old" in r.answer
    assert "It may not reflect traffic now." in r.answer and r.data_sources[0]["freshness"] == "aging"


def test_comparison_ignores_aging_readings():
    seed("whitefield_itpl", 18, 41, minutes_ago=10)
    seed("electronic_city", 36, 45, minutes_ago=70)
    r = ask("Compare Whitefield and Electronic City.")  # no TomTom key in tests: no refresh
    assert "not possible right now" in r.answer and "60 min old" not in r.answer and "70 min old" in r.answer


def test_future_dated_reading_is_rejected():
    seed("mg_road", 30, 40, 0, when=NOW + timedelta(hours=3))
    r = ask("How's traffic on MG Road?")
    assert r.refused and r.refusal_code == "no_live_data" and "30 km/h" not in r.answer


def test_live_answer_never_claims_a_cause():
    seed("whitefield_itpl", 10, 40, minutes_ago=5)
    with session_scope() as s:
        s.add(Incident(source="tomtom", external_id="t2", category="accident", lat=12.986, lon=77.731,
                       status="published", active=True, last_seen_at=NOW - timedelta(minutes=2)))
    r = ask("Why is traffic so bad in Whitefield?")
    assert r.intent == intent.LIVE_TRAFFIC
    assert "not confirmed as the cause of the speeds above" in r.answer and "does not know why" in r.answer
    assert "because" not in r.answer.lower()


# --------------------------------------------------------------------------- evidence check

def test_verify_numbers_rejects_a_number_not_in_the_data():
    src = [{"kind": "live_observation", "observed_at": NOW.isoformat(), "current_speed_kmph": 18.0,
            "free_flow_speed_kmph": 41.0, "speed_ratio": 0.439}]
    assert facts.verify_numbers(["18 km/h vs 41 km/h (44%)", f"at {facts.ist(NOW)}"], src)
    assert not facts.verify_numbers(["18 km/h vs 41 km/h (55%)"], src)
    assert facts.verify_numbers(["within 2.5 km"], [], allow=["2.5"])


def test_unverifiable_facts_answer_is_withheld():
    bad = facts.FactsAnswer(["- Whitefield: 99 km/h"], [{"kind": "live_observation", "current_speed_kmph": 18.0}])
    r = answer._facts_result(bad, intent.LIVE_TRAFFIC, "test")
    assert r.refused and "couldn't verify every number" in r.answer and "99" not in r.answer and r.data_sources == []


# --------------------------------------------------------------------------- historical

def _ist_today():
    return NOW.astimezone(facts.IST).replace(hour=0, minute=0, second=0, microsecond=0)


def test_yesterday_history_uses_only_yesterdays_readings():
    y = _ist_today() - timedelta(days=1)
    for i, sp in enumerate((20, 24, 28, 32)):
        seed("whitefield_itpl", sp, 40, 0, when=y + timedelta(hours=8, minutes=30 * i))
    seed("whitefield_itpl", 40, 40, 0, when=_ist_today() + timedelta(minutes=1))  # today: excluded
    r = ask("How was traffic in Whitefield yesterday?")
    assert r.intent == intent.HISTORICAL_TRAFFIC and not r.refused and r.composer == "facts"
    assert "Historical traffic for yesterday" in r.answer and "not current traffic and not a prediction" in r.answer
    assert "average 65% of free-flow speed (moderate) over 4 readings, ranging from 50% to 80%" in r.answer
    assert DOC_LEAD not in r.answer and r.data_sources[0]["kind"] == "historical_observation"


def test_history_at_an_hour_filters_by_ist_hour():
    base = _ist_today() - timedelta(days=2)
    for d in range(3):
        seed("indiranagar_100ft", 12, 40, 0, when=base - timedelta(days=d) + timedelta(hours=18, minutes=10))
        seed("indiranagar_100ft", 38, 40, 0, when=base - timedelta(days=d) + timedelta(hours=11))
    r = ask("What's traffic usually like at 6 pm in Indiranagar?")
    assert r.intent == intent.HISTORICAL_TRAFFIC and "around 18:00 IST" in r.answer
    assert "average 30% of free-flow speed (severe) over 3 readings" in r.answer


def test_history_with_too_few_readings_is_not_reported():
    seed("hebbal_flyover", 30, 40, minutes_ago=60 * 24 * 2)
    r = ask("How has traffic been in Hebbal over the last 3 days?")
    assert r.refused and r.refusal_code == "no_historical_data" and "fewer than 3 collected readings" in r.answer


def test_citywide_history_ranks_points():
    y = _ist_today() - timedelta(days=1)
    for i in range(3):
        seed("silk_board", 10, 40, 0, when=y + timedelta(hours=9, minutes=10 * i))
        seed("mg_road", 36, 40, 0, when=y + timedelta(hours=9, minutes=10 * i))
    r = ask("Which area had the worst traffic yesterday?")
    assert r.intent == intent.HISTORICAL_TRAFFIC
    first = r.answer.split("Most congested on average:")[1].splitlines()[1]
    assert first.startswith("- Silk Board Junction") and "2 of 26 monitored points" in r.answer


# --------------------------------------------------------------------------- trend

def test_trend_from_real_readings_is_not_a_projection():
    seed("silk_board", 32, 40, minutes_ago=100)
    seed("silk_board", 24, 40, minutes_ago=60)
    seed("silk_board", 16, 40, minutes_ago=5)
    r = ask("Is traffic getting worse at Silk Board?")
    assert r.intent == intent.TRAFFIC_TREND and not r.refused
    assert "congestion has increased. Speed went from 80% of free-flow" in r.answer and "to 40%" in r.answer
    assert "(3 readings)" in r.answer and "not a projection" in r.answer


def test_steady_and_missing_trends():
    seed("mg_road", 30, 40, minutes_ago=80)
    seed("mg_road", 31, 40, minutes_ago=4)
    assert "held roughly steady" in ask("Is traffic getting worse on MG Road?").answer
    seed("domlur_flyover", 30, 40, minutes_ago=4)
    r = ask("Is congestion increasing in Domlur?")
    assert "no earlier reading from the last 2 hours" in r.answer and "not a projection" not in r.answer
    r = ask("Is traffic getting worse at Hebbal?")
    assert r.refused and r.refusal_code == "no_live_data"


def test_citywide_trend():
    seed("silk_board", 36, 40, minutes_ago=90)
    seed("silk_board", 12, 40, minutes_ago=5)
    seed("mg_road", 20, 40, minutes_ago=90)
    seed("mg_road", 36, 40, minutes_ago=5)
    r = ask("Is traffic getting worse?")
    assert r.intent == intent.TRAFFIC_TREND
    assert "Congestion increased at 1, eased at 1 and held roughly steady at 0 of 2 points" in r.answer
    assert "Silk Board Junction (ORR/Hosur Rd): from 90% of free-flow speed" in r.answer


# --------------------------------------------------------------------------- prediction explanation

def test_served_prediction_explains_the_model_and_labels_the_observation(monkeypatch):
    seed("whitefield_itpl", 25, 40, minutes_ago=10)

    def fake_lookup():
        return lambda seg, target: {"segment_id": seg, "target_time": target.isoformat(), "horizon": "60min",
                                    "predicted_speed_ratio": 0.55, "model": "segment-speed-ratio@3", "test_mae": 0.071}

    import forecasting.predictor as predictor
    monkeypatch.setattr(predictor, "forecast_lookup", fake_lookup)
    r = ask("Predict congestion in Whitefield.")
    assert "beating the persistence and historical-average baselines" in r.answer and "test error (MAE)" in r.answer
    assert "latest observation (not a prediction)" in r.answer
    assert [d["kind"] for d in r.data_sources] == ["ml_prediction", "live_observation"]
    assert r.as_of == r.data_sources[1]["observed_at"]  # predictions do not set as_of
