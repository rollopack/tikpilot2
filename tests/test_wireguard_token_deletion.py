"""Regressions for deleting revoked WireGuard API tokens."""

from tests.test_app import (  # noqa: F401
    _as,
    _make_user,
    _wireguard_m2m_token,
    _wireguard_peer_device,
    client,
    router,
)


def test_delete_revoked_token_requires_confirmation_and_preserves_audit(client, router):
    from app.database import query_one

    hub_id = _wireguard_peer_device(client, router, "token-delete-hub")
    raw_token = _wireguard_m2m_token(client, hub_id, scopes={"check_peer"})
    token_id = query_one(
        "SELECT id FROM wg_api_tokens WHERE device_id=? AND label=?",
        (hub_id, "API test"),
    )["id"]
    base = "https://testserver/settings/wireguard-api-tokens"

    active_page = client.get(base)
    assert f'action="/settings/wireguard-api-tokens/{token_id}/delete"' not in active_page.text
    active_response = client.post(f"{base}/{token_id}/delete")
    assert active_response.status_code == 409
    assert query_one("SELECT id FROM wg_api_tokens WHERE id=?", (token_id,)) is not None

    assert client.post(f"{base}/{token_id}/revoke").status_code == 200
    revoked_page = client.get(base)
    assert f'action="/settings/wireguard-api-tokens/{token_id}/delete"' in revoked_page.text
    assert "Delete this revoked API token?" in revoked_page.text
    assert 'aria-label="Delete API test"' in revoked_page.text

    _make_user(client, "token-delete-viewer", ["settings.view"])
    with _as("token-delete-viewer") as limited:
        assert limited.post(f"{base}/{token_id}/delete").status_code == 403
    assert client.post(f"/settings/wireguard-api-tokens/{token_id}/delete").status_code == 426
    assert query_one("SELECT id FROM wg_api_tokens WHERE id=?", (token_id,)) is not None

    deleted = client.post(f"{base}/{token_id}/delete")
    assert deleted.status_code == 200
    assert query_one("SELECT id FROM wg_api_tokens WHERE id=?", (token_id,)) is None
    assert query_one(
        "SELECT id FROM audit_log WHERE action=? AND target=?",
        ("WireGuard API token deleted", "API test"),
    ) is not None
    assert raw_token not in deleted.text
    assert client.get(
        "https://testserver/src/public-api.php?action=check_peer&name=unknown",
        headers={"Authorization": f"Bearer {raw_token}"},
    ).status_code == 401


def test_delete_requires_nonempty_revocation_even_when_expired(client, router):
    from app.database import execute, query_one

    hub_id = _wireguard_peer_device(client, router, "expired-token-delete-hub")
    _wireguard_m2m_token(client, hub_id, scopes={"check_peer"})
    token_id = query_one(
        "SELECT id FROM wg_api_tokens WHERE device_id=?", (hub_id,),
    )["id"]
    execute(
        "UPDATE wg_api_tokens SET revoked_at='',expires_at='2000-01-01 00:00:00' WHERE id=?",
        (token_id,),
    )
    result = client.post(
        f"https://testserver/settings/wireguard-api-tokens/{token_id}/delete",
    )
    assert result.status_code == 409
    assert query_one("SELECT id FROM wg_api_tokens WHERE id=?", (token_id,)) is not None
