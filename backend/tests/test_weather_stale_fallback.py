"""Weather fallback when collected data is stale and the live call fails."""

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete

from core.settings import get_settings
from db.models import WeatherObservation
from db.session import session_scope
from providers.tomtom import ProviderError
from weather import service as weather_service
from weather.service import WeatherService


class FailingProvider:
    async def fetch(self, lat, lon):
        raise ProviderError("Open-Meteo network error (ConnectError)")


def _reset(hours_old=None):
    weather_service._CACHE.clear()
    with session_scope() as s:
        s.execute(delete(WeatherObservation))
        if hours_old is not None:
            s.add(WeatherObservation(
                area="Central", lat=12.9716, lon=77.5946, source="open-meteo",
                observed_at=datetime.now(timezone.utc) - timedelta(hours=hours_old),
                temperature_c=23.5, precipitation_mm=0.0, rain_mm=0.0, weather_code=3,
                wind_speed_kmh=8.0, visibility_m=10000.0,
            ))


def _current():
    return asyncio.run(WeatherService(get_settings(), FailingProvider()).current(12.9716, 77.5946))


def test_stale_reading_returned_with_flag_when_live_fails():
    _reset(hours_old=4)
    value = _current()
    assert value is not None
    assert value["stale"] is True
    assert value["source"] == "open-meteo (collected, stale)"
    assert value["temperature_c"] == 23.5
    observed = datetime.fromisoformat(value["time"])
    observed = observed if observed.tzinfo else observed.replace(tzinfo=timezone.utc)
    assert datetime.now(timezone.utc) - observed > timedelta(hours=3)


def test_fresh_reading_is_not_marked_stale():
    _reset(hours_old=0.25)
    value = _current()
    assert value is not None and "stale" not in value


def test_nothing_returned_when_only_reading_is_older_than_a_day():
    _reset(hours_old=30)
    assert _current() is None


def test_nothing_returned_without_any_reading():
    _reset()
    assert _current() is None
