'use strict';

(() => {
    const notice = document.getElementById('job-stop-notice');
    const items = document.getElementById('job-items');
    if (!notice || !items) { return; }
    function update() {
        notice.hidden = !items.querySelector('[data-failure-limit-stop="true"]');
    }
    new MutationObserver(update).observe(items, { childList: true, subtree: true });
    update();
})();
