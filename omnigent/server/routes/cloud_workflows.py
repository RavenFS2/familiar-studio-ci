"""Authenticated, owner-scoped durable cloud workflow routes."""

from __future__ import annotations

import asyncio
from dataclasses import asdict
from typing import Literal, NoReturn

from fastapi import APIRouter, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field

from omnigent.cloud_execution.workflow_models import (
    CloudWorkflowArtifact,
    CloudWorkflowEvent,
    CloudWorkflowTask,
)
from omnigent.cloud_execution.workflow_service import CloudWorkflowError, CloudWorkflowService
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import AuthProvider
from omnigent.server.routes._auth_helpers import require_user
from omnigent.stores.project_store import ProjectStore


class CreateCloudWorkflowRequest(BaseModel):
    provider: Literal["jules"] = "jules"
    source_id: str = Field(min_length=1, max_length=512)
    starting_branch: str = Field(min_length=1, max_length=255)
    base_sha: str | None = Field(default=None, min_length=7, max_length=64)
    prompt: str = Field(min_length=1, max_length=65_536)
    title: str | None = Field(default=None, min_length=1, max_length=256)
    output_mode: Literal["patch"] = "patch"


def _task_json(task: CloudWorkflowTask) -> dict[str, object]:
    return {
        "id": task.id,
        "object": "cloud.task",
        "project_id": task.project_id,
        "provider": task.provider,
        "source_id": task.source_id,
        "starting_branch": task.starting_branch,
        "base_sha": task.base_sha,
        "state": task.state.value,
        "provider_task_id": task.provider_task_id,
        "web_url": task.web_url,
        "error_code": task.safe_error_code,
        "error": task.safe_error,
        "created_at": task.created_at,
        "updated_at": task.updated_at,
        "terminal_at": task.terminal_at,
    }


def _artifact_json(artifact: CloudWorkflowArtifact) -> dict[str, object]:
    return {
        "id": artifact.id,
        "object": "cloud.artifact",
        "kind": artifact.kind,
        "media_type": artifact.media_type,
        "base_commit": artifact.base_commit,
        "checksum": artifact.checksum,
        "byte_size": artifact.byte_size,
        "created_at": artifact.created_at,
    }


def _event_json(event: CloudWorkflowEvent) -> dict[str, object]:
    return {
        "id": event.id,
        "object": "cloud.event",
        "provider_event_id": event.provider_event_id,
        "occurred_at": event.occurred_at,
        "originator": event.originator,
        "description": event.description,
        "artifacts": [_artifact_json(item) for item in event.artifacts],
    }


def _raise_workflow_error(exc: CloudWorkflowError) -> NoReturn:
    raise OmnigentError(str(exc), code=exc.code) from exc


def create_cloud_workflows_router(
    *,
    service: CloudWorkflowService,
    project_store: ProjectStore,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    router = APIRouter()

    @router.get("/cloud/providers/{provider_name}")
    async def provider_status(request: Request, provider_name: str) -> dict[str, object]:
        require_user(request, auth_provider)
        status = service.registry.status(provider_name)
        if bool(status["configured"]):
            capabilities = asdict(service.registry.provider(provider_name).capabilities)
        else:
            capabilities = None
        return {**status, "capabilities": capabilities, "workflow": "patch_only"}

    async def _owned_project(request: Request, project_id: str) -> str | None:
        user_id = require_user(request, auth_provider)
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return user_id

    @router.post("/projects/{project_id}/cloud/tasks")
    async def create_task(
        request: Request, project_id: str, body: CreateCloudWorkflowRequest
    ) -> dict[str, object]:
        user_id = await _owned_project(request, project_id)
        try:
            task = await service.create(
                project_id=project_id,
                user_id=user_id,
                provider_name=body.provider,
                source_id=body.source_id,
                starting_branch=body.starting_branch,
                base_sha=body.base_sha,
                prompt=body.prompt,
                title=body.title,
            )
        except CloudWorkflowError as exc:
            _raise_workflow_error(exc)
        return _task_json(task)

    @router.get("/projects/{project_id}/cloud/tasks")
    async def list_tasks(request: Request, project_id: str) -> dict[str, object]:
        user_id = await _owned_project(request, project_id)
        tasks = await asyncio.to_thread(
            service.store.list_tasks, project_id=project_id, user_id=user_id
        )
        return {"object": "list", "data": [_task_json(task) for task in tasks]}

    async def _owned_task(
        request: Request, project_id: str, task_id: str
    ) -> tuple[str | None, CloudWorkflowTask]:
        user_id = await _owned_project(request, project_id)
        task = await asyncio.to_thread(
            service.store.get, task_id, project_id=project_id, user_id=user_id
        )
        if task is None:
            raise OmnigentError("Cloud task not found", code=ErrorCode.NOT_FOUND)
        return user_id, task

    @router.get("/projects/{project_id}/cloud/tasks/{task_id}")
    async def get_task(request: Request, project_id: str, task_id: str) -> dict[str, object]:
        _, task = await _owned_task(request, project_id, task_id)
        return _task_json(task)

    @router.get("/projects/{project_id}/cloud/tasks/{task_id}/events")
    async def list_events(
        request: Request,
        project_id: str,
        task_id: str,
        limit: int = Query(default=50, ge=1, le=100),
    ) -> dict[str, object]:
        await _owned_task(request, project_id, task_id)
        events, has_more = await asyncio.to_thread(
            service.store.list_event_metadata, task_id, limit=limit
        )
        return {
            "object": "list",
            "data": [_event_json(event) for event in events],
            "has_more": has_more,
        }

    async def _owned_artifact(
        request: Request, project_id: str, task_id: str, artifact_id: str
    ) -> CloudWorkflowArtifact:
        user_id, _ = await _owned_task(request, project_id, task_id)
        artifact = await asyncio.to_thread(
            service.store.get_artifact,
            artifact_id,
            task_id=task_id,
            project_id=project_id,
            user_id=user_id,
        )
        if artifact is None:
            raise OmnigentError("Cloud artifact not found", code=ErrorCode.NOT_FOUND)
        return artifact

    @router.get("/projects/{project_id}/cloud/tasks/{task_id}/artifacts/{artifact_id}/preview")
    async def preview_artifact(
        request: Request,
        project_id: str,
        task_id: str,
        artifact_id: str,
        limit: int = Query(default=8192, ge=1, le=65_536),
    ) -> dict[str, object]:
        artifact = await _owned_artifact(request, project_id, task_id, artifact_id)
        return {
            **_artifact_json(artifact),
            "content": artifact.content[:limit],
            "truncated": len(artifact.content) > limit,
        }

    @router.get("/projects/{project_id}/cloud/tasks/{task_id}/artifacts/{artifact_id}/download")
    async def download_artifact(
        request: Request, project_id: str, task_id: str, artifact_id: str
    ) -> Response:
        artifact = await _owned_artifact(request, project_id, task_id, artifact_id)
        media_type = (
            artifact.media_type
            if artifact.media_type in {"text/plain", "text/x-diff"}
            else "text/plain"
        )
        return Response(
            artifact.content,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="cloud-artifact-{artifact.id}.patch"'
            },
        )

    return router
