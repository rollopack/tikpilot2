from __future__ import annotations

import re

from tests.test_app import client


def test_language_picker_shows_current_language_and_alternative(client):
    client.get("/lang/en?next=/devices")

    page = client.get("/devices").text

    assert page.count('<details class="language-picker">') == 2
    assert page.count('aria-label="Change language: English"') == 2
    assert page.count('class="language-option current" aria-current="true"') == 2
    current_options = re.findall(
        r'class="language-option current" aria-current="true">\s*<span>English</span>',
        page,
    )
    assert len(current_options) == 2
    assert re.search(r'href="/lang/it\?next=/devices"', page)

    client.get("/lang/it?next=/devices")
    italian_page = client.get("/devices").text
    assert italian_page.count('aria-label="Cambia lingua: Italiano"') == 2
    assert italian_page.count('class="language-option current" aria-current="true"') == 2

    client.get("/lang/en?next=/devices")
