from __future__ import annotations

import re

from tests.test_app import _add_device, client, router


def test_topbar_offline_indicator_labels_the_monitoring_link(client, router):
    from app.database import execute

    device_id = _add_device(client, router, "topbar-offline-indicator")
    execute("UPDATE devices SET status='offline' WHERE id=?", (device_id,))

    page = client.get("/devices").text

    assert re.search(r'aria-label="Offline: \d+"', page)
    assert '<span class="topbar-count-label">Offline</span>' in page
    assert 'href="/monitoring"' in page
