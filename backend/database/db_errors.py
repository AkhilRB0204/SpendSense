"""Which database errors mean "the database is unreachable or too slow right now" (answer 503,
the user should retry) rather than a bug (500)."""
from sqlalchemy import exc as sa

# PostgreSQL SQLSTATE codes: 08xxx connection exceptions, 53300 too many connections,
# 57014 query cancelled (statement_timeout), 57P01-57P03 server shutting down / starting up.
_UNAVAILABLE_CODES = ("08", "53300", "57014", "57P01", "57P02", "57P03")
# Driver messages with no SQLSTATE (the connection never got that far, or dropped)
_UNAVAILABLE_TEXT = ("could not connect", "connection refused", "server closed the connection",
                     "connection already closed", "terminating connection", "timeout expired",
                     "ssl syscall", "connection timed out", "could not translate host name",
                     "the database system is", "database is locked", "does not allow connections",
                     "does not accept connections", "not currently accepting connections",
                     "canceling statement due to statement timeout", "could not receive data from server",
                     "no connection to the server", "the connection is closed")
# psycopg2's wording for any failure to open a connection ("connection to server at "<host>",
# port <n> failed: ..."): whatever the reason, the database can't be reached right now
_CONNECT_FAILED = ("connection to server at", "connection to server on socket")


def _pgcode(exc) -> str:
    orig = getattr(exc, "orig", None)
    return (getattr(orig, "pgcode", None) or getattr(orig, "sqlstate", None) or "") if orig else ""


def is_unavailable(exc: Exception) -> bool:
    if isinstance(exc, (sa.DisconnectionError, sa.TimeoutError)):
        return True
    if isinstance(exc, sa.DBAPIError) and exc.connection_invalidated:
        return True
    code = _pgcode(exc)
    if code and code.startswith(_UNAVAILABLE_CODES):
        return True
    if isinstance(exc, (sa.OperationalError, sa.InterfaceError)):
        text = str(getattr(exc, "orig", exc)).lower()
        if any(t in text for t in _CONNECT_FAILED) and "failed" in text:
            return True
        return any(t in text for t in _UNAVAILABLE_TEXT)
    return False


def summary(exc: Exception) -> str:
    """One line for the log: error class, SQLSTATE and the driver's first line."""
    orig = getattr(exc, "orig", exc)
    return f"{type(orig).__name__} {_pgcode(exc)} {str(orig).strip().splitlines()[0][:200] if str(orig).strip() else ''}"
