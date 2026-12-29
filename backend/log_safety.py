"""
Keep invite codes out of logs.

Invite codes only travel in the POST body of /households/join, and the app never logs request
bodies. The one place a URL is logged is uvicorn's access log ("POST /households/join?... 200"),
so this filter strips the query string from any access-log line for that route, in case a client
puts the code in the URL anyway (the endpoint then refuses it with 400).
"""
import logging

SENSITIVE_PATHS = ("/households/join",)


def _strip(path):
    if isinstance(path, str) and path.split("?", 1)[0] in SENSITIVE_PATHS:
        return path.split("?", 1)[0]
    return path


class StripSensitiveQuery(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        # uvicorn.access: args = (client_addr, method, full_path, http_version, status_code)
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args = list(record.args)
            args[2] = _strip(args[2])
            record.args = tuple(args)
        return True


def install() -> None:
    logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, StripSensitiveQuery) for f in logger.filters):
        logger.addFilter(StripSensitiveQuery())
