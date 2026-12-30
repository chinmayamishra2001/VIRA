"""Executive protection: people VIRA must never email, forward to, invite to meetings, or show details of.

One shared check for the Teams bot and the web app (they use the same tool handlers). Ported from the Teams bot on
EC2 (core/config.py there), which protected four addresses and matched them anywhere in the text, so
"Name <address>", "a@x.com, b@y.com" and lists are all caught. Blocking too much is the safe direction here.

Where it's checked: send_email, forwarding from an email card, creating or changing meeting attendees (including the
reschedule card), MoM emails (protected attendees are left out), employee details and directory search (protected
people are hidden). prompts.py also tells the model not to try.

VIRA_PROTECTED_EXECUTIVES (optional, comma-separated) adds addresses; it can't remove the built-in ones.
"""
import os

_BUILT_IN = (
    "deepak_barot@stoilmgt.com",
    "deepak.barot@stoilmgt.com",
    "mohit@stoilmgt.com",
    "mohit.barot@stoilmgt.com",
)

PROTECTED = frozenset(_BUILT_IN) | frozenset(
    e.strip().lower() for e in os.getenv("VIRA_PROTECTED_EXECUTIVES", "").replace(";", ",").split(",") if e.strip()
)

MESSAGE = ("❌ Security Restriction: Deepak Barot (CEO) and Mohit Barot (COO) are protected by the executive protection "
           "policy. VIRA can't email them, forward to them, add them to meetings or share their details.")


def is_protected(value) -> bool:
    """True if any protected address appears in value: a string, a list/tuple/set, or a dict such as a Graph
    recipient ({"emailAddress": {"address": ...}}), checked all the way down."""
    if not value:
        return False
    if isinstance(value, dict):
        return any(is_protected(v) for v in value.values())
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(is_protected(v) for v in value)
    text = str(value).strip().lower()
    return any(p in text for p in PROTECTED)
