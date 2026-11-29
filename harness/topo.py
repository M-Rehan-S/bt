"""Build the upload-shaped Mininet star topology used by the benchmark."""

import os


def _require_root():
    if os.geteuid() != 0:
        raise PermissionError("Mininet topology must be run as root (use sudo)")


def build(n, shaper="tbf"):
    """Return (net, tracker, seed, leechers) for an N-leecher star."""
    _require_root()
    if n < 1:
        raise ValueError("n must be at least 1")
    if shaper not in ("tbf", "htb"):
        raise ValueError("shaper must be 'tbf' or 'htb'")

    from mininet.clean import cleanup
    from mininet.link import TCLink
    from mininet.net import Mininet
    from mininet.node import OVSBridge

    # Remove stale Mininet namespaces and bridges before creating this run.
    cleanup()

    net = Mininet(switch=OVSBridge, link=TCLink, controller=None)
    try:
        switch = net.addSwitch("s1")
        tracker = net.addHost("tracker")
        seed = net.addHost("seed")
        leechers = [net.addHost(f"l{i}") for i in range(1, n + 1)]

        seed_params = {"bw": 20}
        leecher_params = {"bw": 5}
        if shaper == "tbf":
            seed_params["use_tbf"] = True
            leecher_params["use_tbf"] = True

        # params1 shapes the host-side interface. The switch side stays uncapped.
        net.addLink(tracker, switch)
        net.addLink(seed, switch, params1=seed_params)
        for leecher in leechers:
            net.addLink(leecher, switch, params1=leecher_params)

        # Building creates host interfaces, making the assigned IPs inspectable.
        net.build()
        expected_hosts = [tracker, seed, *leechers]
        for index, host in enumerate(expected_hosts, start=1):
            expected_ip = f"10.0.0.{index}"
            actual_ip = host.IP()
            assert actual_ip == expected_ip, (
                f"{host.name} has IP {actual_ip}; expected {expected_ip}. "
                "Keep hosts added in tracker, seed, l1..lN order."
            )
    except Exception:
        net.stop()
        raise

    return net, tracker, seed, leechers
