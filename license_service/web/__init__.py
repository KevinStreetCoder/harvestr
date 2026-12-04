"""Trove website layer (account + admin surfaces) served by the license service.

HTML pages live in :mod:`license_service.web.pages`; the browser-side crypto,
styles and page logic are static files under ``web/static`` (mounted at
``/static`` by :func:`license_service.app.create_app`).
"""

from __future__ import annotations

from pathlib import Path

STATIC_DIR = Path(__file__).resolve().parent / "static"

__all__ = ["STATIC_DIR"]
