"""THE reading of an outgoing address: what its host is, and whether it may be fetched.

Two callers judge addresses and must agree on the host: the link-saving paths, through
``quickadd.match_store_by_url`` (is this the chosen store's address?), and the fetcher,
before every request and every redirect hop (is this any host the app may call?).

The reading is deliberately narrow. The string judged here is parsed again by the HTTP
client, so a form that two parsers could read differently is refused, not interpreted:
the authority is ASCII letters, digits, hyphens and dots, plus the scheme's own port.

Nothing is trimmed here: a caller strips the address FIRST and then judges, saves and
requests that one string.
"""

import re
from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443}

# The whole authority: a hostname and optionally a port. No userinfo, brackets, percent
# escapes, backslashes, non-ASCII or trailing dot.
_AUTHORITY_RE = re.compile(r"([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)(?::([0-9]{1,5}))?")

# The seeded stores' hosts, without ``www.``. A new store adds its host here beside its
# seed migration; tests/test_store_addresses.py holds the two equal.
STORE_HOSTS = frozenset(
    {
        "apohem.se",
        "apotea.se",
        "clasohlson.com",
        "dozapotek.se",
        "handlaprivatkund.ica.se",
        "jysk.se",
        "kronansapotek.se",
        "lyko.com",
        "med24.se",
        "rusta.com",
        "willys.se",
    }
)

# Hosts the code calls that are no store's own. Each entry says why and since when.
# ica.se (2027-01-02): the butik's veckoblad, www.ica.se (domain/ica_leaflet.py).
_EXTRA_FETCH_HOSTS = frozenset({"ica.se"})

FETCH_HOSTS = STORE_HOSTS | _EXTRA_FETCH_HOSTS


def _read_host(url: str) -> tuple[str | None, str]:
    """(host without ``www.``, "") for a well-formed address, else (None, why not)."""
    if url != url.strip():
        return None, "space around the address"
    # Checked before parsing: urlsplit silently drops tabs and newlines.
    if any(ord(char) < 32 or ord(char) == 127 for char in url):
        return None, "control character in address"
    try:
        parts = urlsplit(url)
    except ValueError:
        return None, "unreadable address"
    if parts.scheme not in _DEFAULT_PORTS:
        return None, "not an http or https address"
    match = _AUTHORITY_RE.fullmatch(parts.netloc)
    if match is None:
        return None, "no plain host name in address"
    host, port = match.group(1).lower(), match.group(2)
    if port is not None and int(port) != _DEFAULT_PORTS[parts.scheme]:
        return None, "unusual port"
    return host.removeprefix("www."), ""


def site_host(url: str) -> str | None:
    """The address's host, lowercased and without ``www.``; None if the address is refused."""
    return _read_host(url)[0]


def fetch_refusal(url: str) -> str | None:
    """Why this address may not be requested, or None when it may."""
    host, reason = _read_host(url)
    if host is None:
        return reason
    if host not in FETCH_HOSTS:
        return f"host {host} is not one the app calls"
    return None
