from __future__ import annotations

import re
import shutil
import subprocess

import pytest

from tests.test_app import _add_device, client, router

@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_collect_now_reopens_the_inventory_panel_after_success(client, router, tmp_path):
    device_id = _add_device(client, router, "collect-opens-inventory")
    page = client.get(f"/devices/{device_id}").text
    match = re.search(
        r"async function collectPassport\(deviceId\) \{.*?\n    \}",
        page,
        flags=re.DOTALL,
    )
    assert match is not None

    function_file = tmp_path / "collect-passport.js"
    function_file.write_text(match.group(0), encoding="utf-8")
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const button = {disabled: false, textContent: ''};
const stored = new Map([['tikpilot-fold-passport', '1']]);
let reloaded = false;
let request;
const context = {
    event: {target: button},
    T: (text) => text,
    api: async (path, options) => { request = {path, options}; },
    localStorage: {setItem: (key, value) => stored.set(key, value)},
    window: {location: {reload: () => { reloaded = true; }}},
};
const collectPassport = vm.runInNewContext(
    `${fs.readFileSync(process.argv[1], 'utf8')}; collectPassport`,
    context,
);

    (async () => {
        await collectPassport(42);
        assert.equal(request.path, '/api/devices/42/inventory');
        assert.equal(request.options.method, 'POST');
    assert.equal(stored.get('tikpilot-fold-passport'), '0');
    assert.equal(reloaded, true);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    result = subprocess.run(
        [shutil.which("node"), "-e", script, str(function_file)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
