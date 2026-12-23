const jobEtaClock = (() => {
    const node = document.getElementById('job-eta');
    return {serverTime: node ? Date.parse(node.dataset.serverTime) : NaN, start: performance.now()};
})();

function updateJobEta(job) {
    const node = document.getElementById('job-eta');
    if (!node) { return; }
    node.hidden = true;
    if (job.status !== 'running' || job.cancel_flag || !(job.done > 0 && job.done < job.total)
        || typeof job.started_at !== 'string') { return; }
    let timestamp = job.started_at.replace(' ', 'T');
    if (!/(Z|[+-]\d\d:\d\d)$/.test(timestamp)) { timestamp += 'Z'; }
    const started = Date.parse(timestamp);
    const elapsed = jobEtaClock.serverTime + performance.now() - jobEtaClock.start - started;
    if (Number.isFinite(elapsed) && elapsed > 0) {
        const minutes = Math.max(1, Math.ceil(elapsed * (job.total - job.done) / job.done / 60000));
        node.textContent = node.dataset.label.replace('%s', minutes);
        node.hidden = false;
    }
}
