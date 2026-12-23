"""Behavior checks for the retry button without browser dependencies."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_retry_button_confirms_and_reports_errors():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

let handler;
let observer;
let confirm = false;
let calls = 0;
let fail = true;
const button = {
    dataset: {jobId: '42', confirm: 'Confirm'},
    disabled: false,
    addEventListener: (_event, callback) => { handler = callback; },
};
const wrapper = {hidden: true};
const status = {finished: false, classList: {contains: () => status.finished}};
const items = {hasError: false, querySelector: () => items.hasError};
const error = {textContent: ''};
const nodes = {
    'job-retry-failed': button, 'job-retry-wrapper': wrapper,
    'job-status': status, 'job-items': items, 'job-retry-error': error,
};
const context = {
    document: {getElementById: (id) => nodes[id]},
    MutationObserver: class {
        constructor(callback) { observer = callback; }
        observe() {}
    },
    window: {confirm: () => confirm, location: {href: ''}},
    api: async () => {
        calls++;
        if (fail) throw new Error('Denied');
        return {job_id: 99};
    },
};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);

(async () => {
    assert.equal(wrapper.hidden, true);
    status.finished = true;
    items.hasError = true;
    observer();
    assert.equal(wrapper.hidden, false);
    await handler();
    assert.equal(calls, 0);
    confirm = true;
    await handler();
    assert.equal(error.textContent, 'Denied');
    assert.equal(button.disabled, false);
    fail = false;
    await handler();
    assert.equal(error.textContent, '');
    assert.equal(context.window.location.href, '/jobs/99');
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    javascript = Path(__file__).resolve().parent.parent / "static" / "job_retry.js"
    result = subprocess.run(
        [shutil.which("node"), "-e", script, str(javascript)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
