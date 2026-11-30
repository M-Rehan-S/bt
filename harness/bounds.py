"""Theoretical distribution-time bounds shared by the harness and analysis."""

F_MBIT = 419.4304
US = 20
UI = 5


def d_cs(n):
    """Client-server lower bound in seconds (downloads are uncapped)."""
    if n < 1:
        raise ValueError("n must be positive")
    return n * F_MBIT / US


def d_p2p(n):
    """P2P lower bound in seconds (downloads are uncapped)."""
    if n < 1:
        raise ValueError("n must be positive")
    return max(F_MBIT / US, n * F_MBIT / (US + n * UI))
