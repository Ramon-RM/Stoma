"""
logs/logger.py
--------------
Structured logging for Stoma backend.
Every service imports get_logger(__name__) — one line setup.
In production (Railway), logs are JSON so they're searchable.
In development, logs are human-readable with colour.
"""

import logging
import sys
import os


def get_logger(name: str) -> logging.Logger:
    """
    Returns a configured logger for the given module name.
    Usage:  logger = get_logger(__name__)
    """
    logger = logging.getLogger(name)

    if logger.handlers:
        return logger  # already configured

    env     = os.getenv("ENVIRONMENT", "development")
    level   = logging.DEBUG if env == "development" else logging.INFO

    logger.setLevel(level)

    handler = logging.StreamHandler(sys.stdout)
    handler.setLevel(level)

    if env == "production":
        # JSON format for Railway log aggregation
        fmt = logging.Formatter(
            '{"time":"%(asctime)s","level":"%(levelname)s","module":"%(name)s","msg":"%(message)s"}'
        )
    else:
        # Human readable for local dev
        fmt = logging.Formatter(
            "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%H:%M:%S"
        )

    handler.setFormatter(fmt)
    logger.addHandler(handler)
    logger.propagate = False

    return logger