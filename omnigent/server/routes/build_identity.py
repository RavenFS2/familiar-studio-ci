"""``GET /v1/build-identity`` — what this deployment is actually running."""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from pydantic import BaseModel

from omnigent.server.build_provenance import BuildProvenance


class BuildIdentityResponse(BaseModel):
    """The three commit ids of one deployment and the verdict over them.

    :param source: HEAD of the configured source checkout, or ``null`` when
        no checkout is configured or it could not be read.
    :param packaged: Commit the build artifact on disk was made from.
    :param live: Commit the running server process itself was built from.
    :param matches: ``true`` only when all three are known and agree;
        ``null`` whenever any of them is unknown.
    :param rebuild_required: ``true`` when source and package are both known
        and differ; ``null`` when either is unknown.
    :param reason_codes: Ordered explanation, e.g. ``REBUILD_REQUIRED``,
        ``RESTART_REQUIRED``, ``SOURCE_UNKNOWN``, ``IDENTICAL``.
    """

    source: str | None
    packaged: str | None
    live: str | None
    matches: bool | None
    rebuild_required: bool | None
    reason_codes: list[str]


def create_build_identity_router(provenance: BuildProvenance | None = None) -> APIRouter:
    """Build the provenance endpoint.

    :param provenance: Resolver to use; a default one reads the configured
        source checkout and this process's build stamp.
    :returns: The configured router (mounted under ``/v1``).
    """
    resolver = provenance or BuildProvenance()
    router = APIRouter()

    @router.get("/build-identity", response_model=BuildIdentityResponse)
    async def build_identity() -> BuildIdentityResponse:
        """
        Report the source, packaged and live commit ids of this deployment.

        Unauthenticated like ``/v1/info``, and for the same reason: it
        exposes no session state, only which build is serving. Every value is
        read independently and an unreadable one is reported as ``null`` —
        the endpoint never answers "match" on evidence it does not have.
        """
        identity = await asyncio.to_thread(resolver.identity)
        return BuildIdentityResponse(
            source=identity.source,
            packaged=identity.packaged,
            live=identity.live,
            matches=identity.matches,
            rebuild_required=identity.rebuild_required,
            reason_codes=list(identity.reason_codes),
        )

    return router
