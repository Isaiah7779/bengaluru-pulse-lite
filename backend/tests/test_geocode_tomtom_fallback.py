"""TomTom Search answers place search when Photon is unreachable (e.g. blocked from the host)."""

from __future__ import annotations

import httpx
import pytest

from core.settings import get_settings
from geocoding import service, tomtom_search
from providers.tomtom import ProviderError

CMRIT = {
    "type": "POI", "id": "IN/POI/p0/1",
    "poi": {"name": "CMR Institute of Technology", "categories": ["college/university"]},
    "address": {"streetName": "AECS Layout", "municipalitySubdivision": "Kundalahalli",
                "municipality": "Bengaluru", "postalCode": "560037"},
    "position": {"lat": 12.9662, "lon": 77.7115},
}
MUMBAI = {"type": "Geography", "id": "x", "address": {"municipalitySubdivision": "Andheri"},
          "position": {"lat": 19.07, "lon": 72.87}}


class FakeTomTom:
    def __init__(self, payload=None, error=None):
        self.payload, self.error, self.calls = payload, error, []

    async def _request(self, method, path, **kw):
        self.calls.append((path, kw["params"]))
        if self.error:
            raise self.error
        return self.payload


@pytest.fixture
def photon_down(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "geocode_fallback_enabled", True)
    monkeypatch.setattr(settings, "photon_url", "http://photon.test")
    monkeypatch.setattr(settings, "tomtom_search_fallback", True)
    monkeypatch.setattr(type(settings), "tomtom_key", property(lambda self: "test-key"))
    service._PHOTON_CACHE.clear()
    service._PHOTON_STATE.update(backoff_until=0.0, down_until=0.0)
    photon_calls = []

    def transport(req):
        photon_calls.append(req)
        raise httpx.ConnectError("blocked", request=req)

    monkeypatch.setattr(service, "async_client", lambda timeout: httpx.AsyncClient(transport=httpx.MockTransport(transport)))
    fake = FakeTomTom({"results": [CMRIT, MUMBAI]})
    monkeypatch.setattr(tomtom_search, "TomTomProvider", lambda settings: fake)
    yield {"tomtom": fake, "photon_calls": photon_calls}
    service._PHOTON_CACHE.clear()
    service._PHOTON_STATE.update(backoff_until=0.0, down_until=0.0)


def test_tomtom_answers_when_photon_is_down(client, photon_down):
    r = client.get("/v1/geocode/search", params={"q": "cmr"})
    assert r.status_code == 200
    body = r.json()
    assert [x["name"] for x in body["results"]] == ["CMR Institute of Technology"]
    hit = body["results"][0]
    assert hit["source"] == "tomtom" and hit["locality"] == "Kundalahalli"
    assert "tomtom" in body["sources"] and "TomTom" in body["attribution"]
    path, params = photon_down["tomtom"].calls[0]
    assert path == "/search/2/search/cmr.json" and params["countrySet"] == "IN"
    assert params["topLeft"] == "13.3,77.3" and params["btmRight"] == "12.7,77.95"


def test_photon_is_skipped_after_a_network_failure_and_tomtom_is_cached(client, photon_down):
    client.get("/v1/geocode/search", params={"q": "cmr"})
    client.get("/v1/geocode/search", params={"q": "cmr"})
    client.get("/v1/geocode/search", params={"q": "indiranagar"})
    assert len(photon_down["photon_calls"]) == 1  # circuit breaker: no second wait on Photon
    assert len(photon_down["tomtom"].calls) == 2  # "cmr" answered from cache the second time


def test_both_down_is_still_an_honest_503(client, photon_down):
    photon_down["tomtom"].error = ProviderError("TomTom search network error")
    r = client.get("/v1/geocode/search", params={"q": "cmr"})
    assert r.status_code == 503 and r.json()["error"]["code"] == "geocoder_unavailable"


def test_ready_reports_fallback(client, photon_down):
    check = client.get("/health/ready").json()["checks"]["place_search"]
    assert check["status"] == "degraded" and check["fallback"] == "tomtom"
