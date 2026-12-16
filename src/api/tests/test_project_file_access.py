from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from fastapi_keycloak_middleware.keycloak_backend import KeycloakBackend

from api.main import app
from helpers import user as users
from routers import file as files


OWNER = {"Authorization": "Bearer owner"}
OTHER_USER = {"Authorization": "Bearer other"}
PROJECT_ID = "download-demo"
GEOJSON = '{"type":"FeatureCollection","features":[]}'
TIFF = b"project GeoTIFF fixture"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    directory = tmp_path / "data" / "7" / PROJECT_ID / "global_geodata"
    directory.mkdir(parents=True)
    (directory / "isozones_cog.tif").write_bytes(TIFF)

    async def decode_test_token(token, *_args, **_kwargs):
        return {
            "sub": token,
            "email": f"{token}@example.invalid",
            "name": token,
            "given_name": token,
            "family_name": "Test",
            "preferred_username": token,
            "realm_access": {"roles": ["local-test"]},
        }

    test_users = {
        "owner@example.invalid": SimpleNamespace(id=7, email="owner@example.invalid"),
        "other@example.invalid": SimpleNamespace(id=8, email="other@example.invalid"),
    }
    project = SimpleNamespace(id=PROJECT_ID, catchment_geojson=GEOJSON, branches_geojson=GEOJSON)
    users_db = Mock()
    users_db.user.find_first.side_effect = lambda *, where: test_users.get(where["email"])
    files_db = Mock()
    files_db.project.find_first.side_effect = lambda *, where: (
        project if where == {"id": PROJECT_ID, "userId": 7} else None
    )
    monkeypatch.setattr(users, "prisma", users_db)
    monkeypatch.setattr(files, "prisma", files_db)
    monkeypatch.setattr(KeycloakBackend, "_get_public_key", lambda _: None)
    monkeypatch.setattr(
        KeycloakBackend, "_get_keycloak_openid",
        lambda _: SimpleNamespace(a_decode_token=decode_test_token),
    )
    monkeypatch.setattr(app, "middleware_stack", None)
    return TestClient(app)


def test_project_files_are_not_served_from_static_paths(client):
    path = f"/data/7/{PROJECT_ID}/global_geodata/isozones_cog.tif"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=OWNER).status_code == 404


@pytest.mark.parametrize(("kind", "payload", "media_type"), [
    ("catchment", GEOJSON.encode(), "application/geo+json"),
    ("branches", GEOJSON.encode(), "application/geo+json"),
    ("isozones", TIFF, "image/tiff"),
])
def test_project_download_requires_ownership(client, kind, payload, media_type):
    path = f"/file/{kind}/{PROJECT_ID}"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=OTHER_USER).status_code == 404

    response = client.get(path, headers=OWNER)
    assert response.status_code == 200
    assert response.headers["content-type"] == media_type
    assert response.content == payload


def test_project_owner_can_request_isozones_byte_range(client):
    response = client.get(
        f"/file/isozones/{PROJECT_ID}", headers={**OWNER, "Range": "bytes=0-3"}
    )
    assert response.status_code == 206
    assert response.content == TIFF[:4]


def test_unscoped_task_download_is_not_exposed(client):
    assert client.get("/file/task-fixture", headers=OWNER).status_code == 404
