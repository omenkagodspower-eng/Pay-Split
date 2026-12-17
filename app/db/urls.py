"""One place that decides which SQLAlchemy dialect a PostgreSQL URL uses.

SQLAlchemy reads a bare ``postgresql://`` URL as the **psycopg2** dialect. This
project installs Psycopg 3 (``psycopg[binary]``), not psycopg2, and Neon hands out
bare ``postgresql://`` connection strings. A URL pasted straight from the Neon
dashboard therefore failed at boot with ``ModuleNotFoundError: No module named
'psycopg2'`` — a failure that never appeared in the test suite, because the test
fixture rewrites the scheme itself.

Normalising in one function, applied where settings are read, is what keeps the
dialect decision out of every call site that happens to build an engine.
"""

from __future__ import annotations

#: The dialect SQLAlchemy must use, matching the installed driver.
PSYCOPG3_SCHEME = "postgresql+psycopg"

#: Schemes SQLAlchemy would otherwise route to psycopg2, plus the driverless alias.
_DRIVERLESS_SCHEMES = frozenset({"postgresql", "postgres"})


def to_psycopg3(url: str) -> str:
    """Return ``url`` with the Psycopg 3 dialect, changing nothing else.

    Only the scheme is replaced. Host, port, credentials, database name and query
    parameters are preserved byte for byte, so a pooled URL stays pooled and a
    direct URL stays direct. A URL that already names a dialect, including an
    explicit ``postgresql+psycopg2://``, is rewritten to Psycopg 3 rather than
    trusted: psycopg2 is not installed, so no other choice can work.
    """
    scheme, separator, remainder = url.partition("://")
    if not separator:
        return url
    if scheme.lower() == PSYCOPG3_SCHEME:
        return url
    if scheme.lower() not in _DRIVERLESS_SCHEMES and not scheme.lower().startswith(
        "postgresql+"
    ):
        return url
    return f"{PSYCOPG3_SCHEME}://{remainder}"
