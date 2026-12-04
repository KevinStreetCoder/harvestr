"""Trove license/metering service (cloud side).

Phase 1 of the commercialization plan: a tiny FastAPI app that is the
*authoritative* source for free-tier metering and the *only* party that can mint
signed entitlement tokens (it holds the private key; the app embeds only the
public key). It stores zero identifying data.

Run it with::

    uvicorn --factory license_service.app:create_app

See :func:`license_service.app.create_app` and the repo README for details.
"""

from __future__ import annotations

from .app import create_app

__all__ = ["create_app"]
__version__ = "0.1.0"
