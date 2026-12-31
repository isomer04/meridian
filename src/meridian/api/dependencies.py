"""Shared API dependencies."""

from __future__ import annotations

import os

from fastapi import HTTPException, Request, status

from meridian.api.models import ErrorResponse
from meridian.application.evaluation_coordinator import EvaluationCoordinator
from meridian.application.run_coordinator import RunCoordinator

DEMO_MODE_ENV = "MERIDIAN_DEMO_MODE"
ENABLED_VALUES = frozenset({"1", "true", "yes"})
AUTHORIZED_LOCAL_HOSTS = frozenset({"127.0.0.1", "::1", "testclient"})

_coordinator = RunCoordinator()
_evaluation_coordinator = EvaluationCoordinator()


def get_run_coordinator() -> RunCoordinator:
    return _coordinator


def get_evaluation_coordinator() -> EvaluationCoordinator:
    return _evaluation_coordinator


def require_auto_approve_allowed(requested: bool, http_request: Request) -> None:
    """Refuse to bypass the human gates outside a local demonstration.

    Every route that can start a run calls this. A gate that one route enforces and
    another does not is not a gate.
    """
    demo_mode = os.environ.get(DEMO_MODE_ENV, "").lower() in ENABLED_VALUES
    client_host = http_request.client.host if http_request.client else None
    if requested and not (demo_mode and client_host in AUTHORIZED_LOCAL_HOSTS):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=ErrorResponse(
                code="auto_approve_forbidden",
                message="auto-approval requires demonstration mode and an authorized local caller",
            ).model_dump(),
        )
