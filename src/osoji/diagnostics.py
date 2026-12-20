"""Keep progress and diagnostics off the command result stream."""

import sys


def diagnostic(message: str = "", *, end: str = "\n") -> None:
    """Write to stderr immediately, including partial progress lines."""
    print(message, file=sys.stderr, end=end, flush=True)
