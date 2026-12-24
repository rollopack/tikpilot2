(() => {
    function filterPeers(peers, options = {}) {
        const needle = String(options.query || '').trim().toLocaleLowerCase();
        return peers.filter((peer) => {
            if (options.hideManaged && Array.isArray(peer.managed_devices)
                && peer.managed_devices.length > 0) return false;
            if (options.hideOffline && (peer.disabled || !peer.connected)) return false;
            return [peer.name, peer.ip, peer.endpoint]
                .some((value) => String(value || '').toLocaleLowerCase().includes(needle));
        });
    }

    window.TikpilotWireguardPeerFilters = Object.freeze({filterPeers});
})();
