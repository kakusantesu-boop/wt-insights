from __future__ import annotations

import logging
import os

from fastapi import APIRouter, Header, HTTPException, Request, Response

from ..config import public_base_url
from ..db import connect
from ..lookup import service
from ..lookup.auth import (
    LookupAuthUnavailable,
    LookupPrincipal,
    LookupRateLimited,
    LookupUnauthorized,
    authenticate_lookup,
    get_lookup_quota,
)
from ..lookup.schemas import CreateLookupJobRequest
from ..lookup.worker import queue_lookup_job

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1/lookup", tags=["private lookup"])


def _principal(authorization: str | None) -> LookupPrincipal:
    try:
        return authenticate_lookup(authorization)
    except LookupAuthUnavailable as exc:
        raise HTTPException(
            status_code=503, detail="lookup API authentication is not configured"
        ) from exc
    except LookupUnauthorized as exc:
        raise HTTPException(
            status_code=401,
            detail="invalid lookup bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc


def _rate_limit(exc: LookupRateLimited) -> HTTPException:
    return HTTPException(
        status_code=429,
        detail="lookup request limit exceeded",
        headers={"Retry-After": str(exc.retry_after)},
    )


def _ttl_seconds() -> int:
    try:
        return max(60, int(os.environ.get("WT_LOOKUP_JOB_TTL_SECONDS", "3600")))
    except ValueError:
        return 3600


@router.post("/jobs", status_code=202)
def create_lookup_job(
    payload: CreateLookupJobRequest,
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
) -> dict:
    principal = _principal(authorization)
    quota = get_lookup_quota()
    try:
        quota.check_request(principal.fingerprint)
    except LookupRateLimited as exc:
        raise _rate_limit(exc) from exc

    conn = connect()
    reserved = False
    try:
        for fingerprint in service.cleanup_expired_jobs(conn):
            quota.release_job(fingerprint)
        existing = service.find_job_by_request(
            conn,
            fingerprint=principal.fingerprint,
            client_request_id=payload.client_request_id,
        )
        if existing is None:
            try:
                quota.reserve_job(principal.fingerprint)
                reserved = True
            except LookupRateLimited as exc:
                raise _rate_limit(exc) from exc
        try:
            job_id, created = service.create_job(
                conn,
                fingerprint=principal.fingerprint,
                client_request_id=payload.client_request_id,
                scope=payload.scope,
                entries=[entry.model_dump() for entry in payload.entries],
                ttl_seconds=_ttl_seconds(),
                owner_user_id=principal.user_id,
            )
        except service.LookupIdempotencyConflict as exc:
            if reserved:
                quota.release_job(principal.fingerprint)
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception:
            if reserved:
                quota.release_job(principal.fingerprint)
            raise

        if not created and reserved:
            quota.release_job(principal.fingerprint)
            reserved = False
        if created and not queue_lookup_job(job_id):
            service.delete_job(
                conn, job_id=job_id, fingerprint=principal.fingerprint
            )
            quota.release_job(principal.fingerprint)
            raise HTTPException(
                status_code=503,
                detail="lookup worker queue is unavailable",
                headers={"Retry-After": "2"},
            )
        base = public_base_url(request)
        result = service.snapshot(
            conn,
            job_id,
            fingerprint=principal.fingerprint,
            base_url=base,
        )
        result["created"] = created
        result["poll_url"] = f"{base}/api/v1/lookup/jobs/{job_id}"
        response.headers["Cache-Control"] = "no-store"
        if created:
            logger.info(
                "lookup job accepted job=%s key=%s entries=%d",
                job_id,
                principal.fingerprint,
                len(payload.entries),
            )
        return result
    finally:
        conn.close()


@router.get("/jobs/{job_id}")
def get_lookup_job(
    job_id: str,
    request: Request,
    response: Response,
    authorization: str | None = Header(default=None),
) -> dict:
    principal = _principal(authorization)
    quota = get_lookup_quota()
    try:
        quota.check_request(principal.fingerprint)
    except LookupRateLimited as exc:
        raise _rate_limit(exc) from exc
    conn = connect()
    try:
        for fingerprint in service.cleanup_expired_jobs(conn):
            quota.release_job(fingerprint)
        try:
            result = service.snapshot(
                conn,
                job_id,
                fingerprint=principal.fingerprint,
                base_url=public_base_url(request),
            )
        except service.LookupJobNotFound as exc:
            # Owner isolation deliberately uses the same response as a missing job.
            raise HTTPException(status_code=404, detail="lookup job not found") from exc
        response.headers["Cache-Control"] = "no-store"
        return result
    finally:
        conn.close()


@router.get("/jobs/{job_id}/result")
def get_lookup_job_result(
    job_id: str,
    response: Response,
    authorization: str | None = Header(default=None),
) -> dict:
    principal = _principal(authorization)
    quota = get_lookup_quota()
    try:
        quota.check_request(principal.fingerprint)
    except LookupRateLimited as exc:
        raise _rate_limit(exc) from exc
    conn = connect()
    try:
        for fingerprint in service.cleanup_expired_jobs(conn):
            quota.release_job(fingerprint)
        try:
            result = service.completed_result(
                conn,
                job_id,
                fingerprint=principal.fingerprint,
            )
        except service.LookupJobNotFound as exc:
            raise HTTPException(
                status_code=404, detail="lookup job not found"
            ) from exc
        except service.LookupResultPending as exc:
            raise HTTPException(
                status_code=409,
                detail="lookup job result is not ready",
                headers={"Retry-After": "2"},
            ) from exc
        except service.LookupResultCorrupt as exc:
            logger.error("lookup result packet is corrupt job=%s", job_id)
            raise HTTPException(
                status_code=503,
                detail="lookup job result is unavailable",
                headers={"Retry-After": "2"},
            ) from exc
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["ETag"] = f'"{result["packet_hash"]}"'
        return result
    finally:
        conn.close()


@router.delete("/jobs/{job_id}", status_code=204)
def delete_lookup_job(
    job_id: str,
    authorization: str | None = Header(default=None),
) -> Response:
    principal = _principal(authorization)
    quota = get_lookup_quota()
    try:
        quota.check_request(principal.fingerprint)
    except LookupRateLimited as exc:
        raise _rate_limit(exc) from exc
    conn = connect()
    try:
        for fingerprint in service.cleanup_expired_jobs(conn):
            quota.release_job(fingerprint)
        conn.execute("BEGIN IMMEDIATE")
        try:
            try:
                job = service._job_row(
                    conn, job_id, fingerprint=principal.fingerprint
                )
            except service.LookupJobNotFound as exc:
                raise HTTPException(
                    status_code=404, detail="lookup job not found"
                ) from exc
            was_active = job["state"] != "completed"
            conn.execute("DELETE FROM lookup_job WHERE id = ?", (job_id,))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if was_active:
            quota.release_job(principal.fingerprint)
        return Response(status_code=204, headers={"Cache-Control": "no-store"})
    finally:
        conn.close()
