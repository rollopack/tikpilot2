import asyncio

import pytest


def test_invalid_admin_networks_prevents_app_startup(monkeypatch):
    from app import main
    from app.config import settings

    monkeypatch.setattr(settings, "admin_networks_raw", "10.0.0.0/33")
    monkeypatch.setattr(settings, "admin_networks", [])
    monkeypatch.setattr(
        main,
        "init_db",
        lambda: pytest.fail("database initialization ran with invalid ADMIN_NETWORKS"),
    )

    async def enter_lifespan():
        async with main.app.router.lifespan_context(main.app):
            pass

    with pytest.raises(ValueError, match="ADMIN_NETWORKS"):
        asyncio.run(enter_lifespan())


@pytest.mark.parametrize(
    "raw",
    ("", "   ", "10.0.0.0/8", "10.0.0.0/8, invalid"),
)
def test_empty_or_partially_valid_admin_networks_remain_accepted(monkeypatch, raw):
    from app import main
    from app.config import settings
    from app.netguard import parse_networks

    monkeypatch.setattr(settings, "admin_networks_raw", raw)
    monkeypatch.setattr(settings, "admin_networks", parse_networks(raw))

    main._validate_admin_networks()
