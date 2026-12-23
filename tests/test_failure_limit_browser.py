"""Behavior check for updating the failure-limit notice."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_failure_limit_notice_updates_when_results_change():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
let update;
const notice = {hidden: true};
const items = {stopped: false, querySelector: () => items.stopped};
const context = {
    document: {getElementById: (id) => ({
        'job-stop-notice': notice,
        'job-items': items,
    })[id]},
    MutationObserver: class {
        constructor(callback) { update = callback; }
        observe() {}
    },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
assert.equal(notice.hidden, true);
items.stopped = true;
update();
assert.equal(notice.hidden, false);
items.stopped = false;
update();
assert.equal(notice.hidden, true);
"""
    javascript = Path(__file__).resolve().parent.parent / "static" / "job_stop.js"
    result = subprocess.run(
        [shutil.which("node"), "-e", script, str(javascript)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
