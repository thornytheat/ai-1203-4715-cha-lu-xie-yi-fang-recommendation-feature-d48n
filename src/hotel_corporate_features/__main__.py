from __future__ import annotations

import json
import logging
import os
import sys
from typing import Sequence

from hotel_corporate_features.cli import run_cli


def configure_runtime_logging() -> None:
    """Initialize structured stderr logging using the configured log level."""
    level_name = os.environ.get("HCF_LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)
    logging.basicConfig(
        level=level,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def invoke_entrypoint(argv: Sequence[str] | None = None) -> int:
    """Run CLI entrypoint with clean JSON error diagnostics on stderr."""
    configure_runtime_logging()
    try:
        return run_cli(argv)
    except (FileNotFoundError, ValueError, KeyError) as exc:
        payload = {"error": type(exc).__name__, "detail": str(exc)}
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(invoke_entrypoint())
