'use strict';

(() => {
    const button = document.getElementById('job-retry-failed');
    const wrapper = document.getElementById('job-retry-wrapper');
    const status = document.getElementById('job-status');
    const items = document.getElementById('job-items');
    const errorMessage = document.getElementById('job-retry-error');
    if (!button || !wrapper || !status || !items || !errorMessage) { return; }

    function updateVisibility() {
        const finished = status.classList.contains('done') || status.classList.contains('cancelled');
        wrapper.hidden = !finished || !items.querySelector('[data-retryable="true"]');
    }

    const observer = new MutationObserver(updateVisibility);
    observer.observe(status, { attributes: true });
    observer.observe(items, { childList: true, subtree: true });
    updateVisibility();

    button.addEventListener('click', async () => {
        if (!window.confirm(button.dataset.confirm)) { return; }
        errorMessage.textContent = '';
        button.disabled = true;
        try {
            const result = await api(`/api/jobs/${button.dataset.jobId}/retry-failed`, {
                method: 'POST',
            });
            window.location.href = `/jobs/${result.job_id}`;
        } catch (error) {
            errorMessage.textContent = error.message;
            button.disabled = false;
        }
    });
})();
