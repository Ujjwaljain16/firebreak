"""The committed eval reports, for the evals page."""

from typing import Any

from fastapi import APIRouter, HTTPException, Request, status

from firebreak.api import eval_reports
from firebreak.api.access import Viewer

router = APIRouter()


@router.get("/v1/evals/reports")
def eval_listing(request: Request, caller: Viewer) -> dict[str, Any]:
    return {"reports": eval_reports.listing(request.app.state.reports)}


@router.get("/v1/evals/reports/{name}")
def eval_report(request: Request, name: str, caller: Viewer) -> dict[str, Any]:
    found = eval_reports.read(request.app.state.reports, name)
    if found is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"no report {name}")
    return found
