"""Job ETA stays approximate and leaves the existing API response unchanged."""

from pathlib import Path
import shutil
import subprocess

import pytest

from tests.test_app import client  # noqa: F401


def test_job_page_has_server_time_for_eta(client):
    from app.database import execute, utcnow

    job = execute(
        "INSERT INTO jobs(action, status, total, done, started_at, created_at) "
        "VALUES ('check', 'running', 4, 2, ?, ?)",
        ("2026-01-01 00:00:00", utcnow()),
    )
    try:
        response = client.get(f"/api/jobs/{job}")
        assert "eta_seconds" not in response.json()
        page = client.get(f"/jobs/{job}").text
        assert 'id="job-eta"' in page
        assert 'data-server-time="' in page
    finally:
        execute("UPDATE jobs SET status='done' WHERE id=?", (job,))


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is unavailable")
def test_eta_display_uses_progress_and_hides_when_unknown():
    script = r"""
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const node = {hidden: true, textContent: '', dataset: {
    label: 'About %s min remaining', serverTime: '2026-01-01T00:01:00+00:00'
}};
const context = {document: {getElementById: () => node}, performance: {now: () => 0}};
vm.runInNewContext(fs.readFileSync(process.argv[1], 'utf8'), context);
const job = {status: 'running', cancel_flag: 0, done: 2, total: 5,
             started_at: '2026-01-01 00:00:00'};
context.updateJobEta(job);
assert.equal(node.hidden, false);
assert.equal(node.textContent, 'About 2 min remaining');
for (const changes of [
    {status: 'pending'}, {status: 'done'}, {cancel_flag: 1}, {done: 0},
    {done: 5}, {started_at: null}, {started_at: 'invalid'},
    {started_at: '2026-01-01 00:02:00'},
]) {
    context.updateJobEta({...job, ...changes});
    assert.equal(node.hidden, true);
}
"""
    javascript = Path(__file__).resolve().parent.parent / "static" / "job_eta.js"
    result = subprocess.run(
        [shutil.which("node"), "-e", script, str(javascript)],
        capture_output=True, text=True, timeout=10, check=False,
    )
    assert result.returncode == 0, result.stderr
