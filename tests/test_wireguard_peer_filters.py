"""Behavior checks for filtering the WireGuard peer list."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_peer_filters_combine_fleet_offline_and_search_criteria():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const context = {window: {}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);

const peers = [
    {name: 'Managed online', ip: '10.0.0.2', endpoint: '',
        connected: true, disabled: false, managed_devices: [{id: 1}]},
    {name: 'Unknown online', ip: '10.0.0.3', endpoint: '',
        connected: true, disabled: false, managed_devices: []},
    {name: 'Unknown offline', ip: '10.0.0.4', endpoint: '',
        connected: false, disabled: false, managed_devices: []},
    {name: 'Managed disabled', ip: '10.0.0.5', endpoint: '',
        connected: false, disabled: true, managed_devices: [{id: 2}]},
];
const filter = context.window.TikpilotWireguardPeerFilters.filterPeers;

assert.deepEqual(
    filter(peers, {hideManaged: true, hideOffline: false, query: ''})
        .map((peer) => peer.name),
    ['Unknown online', 'Unknown offline'],
);
assert.deepEqual(
    filter(peers, {hideManaged: false, hideOffline: true, query: ''})
        .map((peer) => peer.name),
    ['Managed online', 'Unknown online'],
);
assert.deepEqual(
    filter(peers, {hideManaged: true, hideOffline: true, query: 'unknown'})
        .map((peer) => peer.name),
    ['Unknown online'],
);
assert.equal(
    filter(peers, {hideManaged: false, hideOffline: false, query: '10.0.0.5'}).length,
    1,
);
"""
    javascript = (
        Path(__file__).resolve().parent.parent
        / "static"
        / "wireguard_peer_filters.js"
    )
    result = subprocess.run(
        [shutil.which("node"), "-e", script, str(javascript)],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
