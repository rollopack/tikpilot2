"""Regression tests for opt-in fleet enrollment via the WireGuard M2M API."""

import pytest

from tests.test_app import (  # noqa: F401
    _wireguard_m2m_token,
    _wireguard_peer_device,
    client,
    router,
)

URL = "https://testserver/src/public-api.php?action=create_peer"


def _headers(client, router, scopes):
    device_id = _wireguard_peer_device(client, router, "fleet-api-hub")
    token = _wireguard_m2m_token(client, device_id, scopes=scopes)
    return {"Authorization": f"Bearer {token}"}


def test_fleet_enrollment_requires_its_own_token_scope(client, router):
    headers = _headers(client, router, {"create_peer"})
    response = client.post(URL, headers=headers, json={
        "name": "unprivileged-peer",
        "add_to_fleet": True,
        "device": {"username": "operator", "password": "example-password"},
    })

    assert response.status_code == 403
    assert not any(peer.get("name") == "unprivileged-peer" for peer in router.wg_peers)


def test_fleet_enrollment_creates_device_with_tunnel_ip(client, router, request):
    from app.crypto import decrypt
    from app.database import execute, query_one

    headers = _headers(client, router, {"create_peer", "add_to_fleet"})
    response = client.post(URL, headers=headers, json={
        "name": "fleet-api-peer",
        "add_to_fleet": True,
        "device": {
            "username": "operator",
            "password": "example-password",
            "api_port": 18728,
            "use_ssl": True,
        },
    })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    request.addfinalizer(lambda: execute("DELETE FROM devices WHERE id=?", (body["device"]["id"],)))
    device = query_one("SELECT * FROM devices WHERE id=?", (body["device"]["id"],))
    assert device["name"] == "fleet-api-peer"
    assert device["host"] == body["peer"]["ip"]
    assert device["username"] == "operator"
    assert device["api_port"] == 18728
    assert device["use_ssl"] == 1
    assert decrypt(device["password_enc"]) == "example-password"
    assert "example-password" not in response.text
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("device", [
    {},
    {"username": ""},
    {"username": "operator", "api_port": 0},
    {"username": "operator", "use_ssl": "yes"},
    {"username": "operator", "host": "192.0.2.1"},
    {"username": "operator", "password": 123},
])
def test_invalid_fleet_data_rejected_before_peer_creation(client, router, device):
    headers = _headers(client, router, {"create_peer", "add_to_fleet"})
    response = client.post(URL, headers=headers, json={
        "name": "invalid-fleet-peer", "add_to_fleet": True, "device": device,
    })

    assert response.status_code == 400
    assert not any(peer.get("name") == "invalid-fleet-peer" for peer in router.wg_peers)


def test_failed_fleet_insertion_keeps_peer_and_returns_export(client, router, monkeypatch):
    from app.routes import wireguard_api

    headers = _headers(client, router, {"create_peer", "add_to_fleet"})

    def fail_insert(*_args, **_kwargs):
        raise RuntimeError("simulated database failure")

    monkeypatch.setattr(wireguard_api, "_add_peer_to_fleet", fail_insert)
    response = client.post(URL, headers=headers, json={
        "name": "partial-fleet-peer", "add_to_fleet": True,
        "device": {"username": "operator", "password": "example-password"},
    })

    body = response.json()
    assert body["success"] is False
    assert body["code"] == "fleet_add_failed"
    assert body["peer"]["name"] == "partial-fleet-peer"
    assert body["peer"]["config"]
    assert "device" not in body
    assert any(peer.get("name") == "partial-fleet-peer" for peer in router.wg_peers)
    assert "simulated database failure" not in response.text
    assert "example-password" not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_invalid_add_to_fleet_flag_does_not_create_peer(client, router):
    headers = _headers(client, router, {"create_peer"})
    response = client.post(URL, headers=headers, json={
        "name": "invalid-flag-peer", "add_to_fleet": "yes",
    })
    assert response.status_code == 400
    assert not any(peer.get("name") == "invalid-flag-peer" for peer in router.wg_peers)


def test_existing_fleet_address_during_creation_reports_partial_failure(
    client, router, monkeypatch, request,
):
    from app.database import execute
    from app.routes import wireguard_api

    headers = _headers(client, router, {"create_peer", "add_to_fleet"})
    create_peer = wireguard_api._create_peer

    def create_and_reserve(*args):
        peer = create_peer(*args)
        duplicate_id = execute(
            "INSERT INTO devices (name,host,username,created_at,updated_at) "
            "VALUES (?,?,?,datetime('now'),datetime('now'))",
            ("other-device", peer["ip"], "operator"),
        )
        request.addfinalizer(lambda: execute("DELETE FROM devices WHERE id=?", (duplicate_id,)))
        return peer

    monkeypatch.setattr(wireguard_api, "_create_peer", create_and_reserve)
    response = client.post(URL, headers=headers, json={
        "name": "duplicate-fleet-peer", "add_to_fleet": True,
        "device": {"username": "operator"},
    })

    assert response.json()["code"] == "fleet_add_failed"
    assert any(peer.get("name") == "duplicate-fleet-peer" for peer in router.wg_peers)


def test_fleet_failure_does_not_log_credentials(client, router, monkeypatch, caplog):
    from app.routes import wireguard_api

    headers = _headers(client, router, {"create_peer", "add_to_fleet"})

    def fail_insert(*_args, **_kwargs):
        raise RuntimeError("example-password")

    monkeypatch.setattr(wireguard_api, "_add_peer_to_fleet", fail_insert)
    response = client.post(URL, headers=headers, json={
        "name": "no-log-peer", "add_to_fleet": True,
        "device": {"username": "operator", "password": "example-password"},
    })
    assert response.json()["code"] == "fleet_add_failed"
    assert "example-password" not in caplog.text


def test_missing_fleet_option_keeps_original_response_and_no_device(client, router):
    from app.database import query_one

    headers = _headers(client, router, {"create_peer", "add_to_fleet"})
    response = client.post(URL, headers=headers, json={"name": "legacy-only-peer"})
    assert response.json()["success"] is True
    assert set(response.json()) == {"success", "peer"}
    assert query_one("SELECT id FROM devices WHERE name=?", ("legacy-only-peer",)) is None


def test_token_settings_allow_selecting_fleet_scope(client, router):
    from app.database import query_one

    hub_id = _wireguard_peer_device(client, router, "scope-settings-hub")
    url = "https://testserver/settings/wireguard-api-tokens"
    page = client.get(url)
    assert 'name="scopes" value="add_to_fleet"' in page.text
    response = client.post(url, data={
        "label": "fleet scope test",
        "target": f"{hub_id}:wg-hub",
        "expires_days": "30",
        "scopes": ["create_peer", "add_to_fleet"],
    })
    assert response.status_code == 200
    row = query_one("SELECT scopes FROM wg_api_tokens WHERE label=?", ("fleet scope test",))
    assert set(row["scopes"].split(",")) == {"create_peer", "add_to_fleet"}
