"""Sets up the log of the web app, the worker and the MCP server.

Whatever LOG_LEVEL is, the log must not contain messages, passwords, tokens or notification addresses. Libraries
can log all of these, and an error can quote them. So text is only written if it is known to be safe, which also
covers libraries that are added later:

- This app's own lines, and those of the web server and the scheduler, are written in full. Keep such data out of them.
- Other libraries only get their warnings and errors written, with the place in their code instead of the text.
- Errors are written with all the places in the code that led to them, but most kinds without their text.
"""

import logging
import sqlite3
import traceback

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
WRITTEN_IN_FULL = ("app", "apscheduler", "uvicorn")
LEFT_OUT = "(text left out, because it could contain private data)"

# The text of these errors is about the system, the code, a backup file as a whole, or an answer from Google Drive
SAFE_KINDS = (AttributeError, ImportError, MemoryError, NameError, OSError, OverflowError)  # only Python's own
SAFE_PACKAGES = ("app", "defusedxml", "googleapiclient", "socket", "ssl", "xml")


def set_up_logging(setting: str) -> None:
    """Send the log to standard error. Standard output belongs to the MCP server when `docker exec` runs it."""
    # `docker run --env-file` keeps the quotes around a value in the file
    name = setting.strip("\"' \t\r\n").upper() or "INFO"
    if name not in LEVELS:
        raise SystemExit(
            f"The app did not start, because LOG_LEVEL is {setting}. It must be one of these: {', '.join(LEVELS)}."
        )
    level = getattr(logging, name)

    handler = logging.StreamHandler()
    handler.setFormatter(SafeFormatter())
    logging.basicConfig(level=max(level, logging.WARNING), handlers=[handler], force=True)
    logging.getLogger("app").setLevel(level)
    logging.getLogger("apscheduler").setLevel(level)
    for logger in map(logging.getLogger, ("uvicorn", "uvicorn.access", "uvicorn.asgi", "uvicorn.error")):
        # At DEBUG, it would write the headers of WebSocket requests, which can contain a token
        logger.setLevel(max(level, logging.INFO))
        if logger.handlers:  # its own, which would write every line in its own way
            logger.handlers.clear()
            logger.propagate = True


class SafeFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        package = record.name.partition(".")[0]
        if package not in WRITTEN_IN_FULL:
            text = f"{record.pathname}:{record.lineno} {LEFT_OUT}"
        elif package == "uvicorn" and record.args:
            # In the address of a request, what follows the question mark can be a search or a login code
            text = record.msg % tuple(arg.partition("?")[0] if isinstance(arg, str) else arg for arg in record.args)
        else:
            text = record.getMessage()

        entry = f"{self.formatTime(record)} [{record.levelname}] {record.name}: {text}"
        if record.exc_info and record.exc_info[1]:
            entry += f"\n{_describe(record.exc_info[1])}"
        # Only an entry's first line starts at the margin, so a user name with a line break in it can't fake an entry
        return "\n    ".join(entry.splitlines())


def _describe(error: BaseException) -> str:
    """Python's usual report of an error and those that led to it, but only with text that is safe."""
    errors = []
    while error is not None and not any(error is later for later in errors):
        errors.append(error)
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return "\nThat led to another error:\n".join(_describe_one(error) for error in reversed(errors))


def _describe_one(error: BaseException) -> str:
    kind = f"{type(error).__module__}.{type(error).__qualname__}".removeprefix("builtins.")
    text = str(error) if _has_safe_text(error) else LEFT_OUT
    report = f"Traceback (most recent call last):\n{''.join(traceback.format_tb(error.__traceback__))}{kind}: {text}"
    if isinstance(error, BaseExceptionGroup):
        report += "".join(f"\nIt includes this error:\n{_describe(part)}" for part in error.exceptions)
    return report


def _has_safe_text(error: BaseException) -> bool:
    if isinstance(error, sqlite3.Error):
        return hasattr(error, "sqlite_errorname")  # if not, it is Python's own, which can quote a damaged message
    package = type(error).__module__.partition(".")[0]
    if package == "builtins" and isinstance(error, SAFE_KINDS):
        return True
    # The XML parser raises a plain ValueError or LookupError if it doesn't know the encoding of a backup
    raised_in = [frame.f_globals.get("__name__") for frame, _ in traceback.walk_tb(error.__traceback__)][-1:]
    return package in SAFE_PACKAGES or raised_in == ["xml.etree.ElementTree"]
