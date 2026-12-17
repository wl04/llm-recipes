"""Construct historical GGUF approvals for compatibility tests."""

from dataclasses import replace

from llm_recipes.application.contracts import Request
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import Review


def legacy_review(app: Launcher, request: Request) -> Review:
    request = replace(request, offline=app.offline or request.offline)
    return app.materials(app.store.identity()).plan(request, allow_legacy_gguf=True)


def admit_legacy_job(app: Launcher, request: Request, submission_id: str) -> str:
    return app.jobs.admit(legacy_review(app, request), submission_id).job_id
