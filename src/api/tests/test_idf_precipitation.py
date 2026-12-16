from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import requests
from fastapi import FastAPI
from fastapi.testclient import TestClient

from routers import discharge


def provider_payload(p30, p100):
    return {"period": {"2030": {"years": {
        "30": {"present": p30, "climate_change": 80},
        "100": {"present": p100, "climate_change": 100},
    }}}}


@pytest.fixture
def lookup(monkeypatch):
    db = Mock()
    http = Mock()
    monkeypatch.setattr(discharge, "prisma", db)
    monkeypatch.setattr(requests, "get", http)
    monkeypatch.delenv("AUGUR_PRECIPITATION_URL", raising=False)
    app = FastAPI()
    app.include_router(discharge.router)
    app.dependency_overrides[discharge.get_user] = lambda: SimpleNamespace(id=7)
    project = SimpleNamespace(Point=SimpleNamespace(easting=12.7085, northing=41.8143, crs="EPSG:4326"))
    db.project.find_unique.return_value = project
    return TestClient(app), project, db, http


@pytest.mark.parametrize("point,wgs84,rainfall", [
    (("EPSG:2056", 2600000, 1200000), (7.438632, 46.951082), (111, 136)),
    (("EPSG:4326", 12.7085, 41.8143), (12.7085, 41.8143), (74, 78)),
])
def test_idf_lookup_projects_and_scales_present_return_levels(lookup, point, wgs84, rainfall):
    client, project, db, http = lookup
    project.Point.crs, project.Point.easting, project.Point.northing = point
    low, high = rainfall
    http.return_value.json.return_value = provider_payload(low, high)

    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})

    assert response.status_code == 200
    assert response.json() == {
        "P_low_1h": low / 3, "P_high_1h": high / 3,
        "P_low_24h": low, "P_high_24h": high, "rp_low": 30, "rp_high": 100,
    }
    db.project.find_unique.assert_called_once_with(where={"id": "demo", "userId": 7}, include={"Point": True})
    assert len(db.mock_calls) == 1
    assert http.call_args.args == ("http://view:3000/precipitation/api/location",)
    assert http.call_args.kwargs["params"] == pytest.approx(
        dict(zip(("lng", "lat"), wgs84, strict=True)), abs=1e-6
    )


def test_idf_lookup_uses_the_configured_endpoint(lookup, monkeypatch):
    client, _, _, http = lookup
    monkeypatch.setenv("AUGUR_PRECIPITATION_URL", "https://www.augur.world/precipitation/api/location")
    http.return_value.json.return_value = provider_payload(74, 78)
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 200
    assert http.call_args.args == ("https://www.augur.world/precipitation/api/location",)


@pytest.mark.parametrize("payload", [
    provider_payload(None, None),
    provider_payload(63, None),
    provider_payload(63, "78"),
    provider_payload(True, 78),
    provider_payload(-1, 78),
    provider_payload(0, 78),
    provider_payload(float("inf"), 78),
    provider_payload(78, 63),
    {"period": {"2030": {"years": {"30": {"present": 63}}}}},
    {"period": {}},
])
def test_idf_lookup_rejects_incomplete_or_invalid_http_200(lookup, payload):
    client, _, db, http = lookup
    http.return_value.json.return_value = payload
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 422
    assert len(db.mock_calls) == 1


@pytest.mark.parametrize("stage,error", [
    ("get", requests.Timeout()),
    ("status", requests.HTTPError()),
    ("json", ValueError("Invalid JSON")),
])
def test_idf_lookup_handles_provider_failure_without_writing(lookup, stage, error):
    client, _, db, http = lookup
    if stage == "get":
        http.side_effect = error
    elif stage == "status":
        http.return_value.raise_for_status.side_effect = error
    else:
        http.return_value.json.side_effect = error
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 502
    assert len(db.mock_calls) == 1


def test_idf_lookup_rejects_unknown_project_without_calling_provider(lookup):
    client, _, db, http = lookup
    db.project.find_unique.return_value = None
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 404
    http.assert_not_called()


def test_idf_lookup_reports_missing_provider_coverage_as_unavailable_data(lookup):
    client, _, db, http = lookup
    http.return_value.status_code = 404
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 422
    assert "no data for this location" in response.json()["detail"]
    http.return_value.json.assert_not_called()
    assert len(db.mock_calls) == 1


@pytest.mark.parametrize("lng,lat", [
    (100.498888, 13.75831),  # Bangkok
    (36.782551, -1.28335),  # Nairobi
    (-46.595701, -23.764942),  # Sao Paulo
    (0, 50), (0, -50),  # coverage edge
])
def test_idf_lookup_accepts_points_inside_rainfall_coverage(lookup, lng, lat):
    client, project, _, http = lookup
    project.Point.easting, project.Point.northing = lng, lat
    http.return_value.json.return_value = provider_payload(137, 169)
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 200
    assert http.call_args.kwargs["params"] == {"lng": lng, "lat": lat}


@pytest.mark.parametrize("lng,lat", [
    (11.45877, 52.296513),  # Magdeburg: provider would snap 258 km south
    (-0.1276, 51.5072),  # London
    (-68.3, -54.8),  # Ushuaia
    (0, 50.001),
])
def test_idf_lookup_rejects_points_outside_rainfall_coverage(lookup, lng, lat):
    client, project, db, http = lookup
    project.Point.easting, project.Point.northing = lng, lat
    response = client.get("/discharge/idf-precipitation", params={"ProjectId": "demo"})
    assert response.status_code == 422
    assert "no data for this location" in response.json()["detail"]
    http.assert_not_called()
    assert len(db.mock_calls) == 1
