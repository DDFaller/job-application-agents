"""Deterministic ranking helpers shared by ingestion and shortlist skills."""

from __future__ import annotations

from dataclasses import asdict
from datetime import date
import json
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from ..auto_apply.matcher import JobMatchScorer


def _url_key(url: str) -> str:
    parsed = urlsplit(url.strip())
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if not key.lower().startswith("utm_")]
    return "url:" + urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), parsed.path.rstrip("/"),
                                urlencode(query), parsed.fragment if parsed.fragment.startswith(("/", "!")) else ""))


def job_identity_keys(job: dict[str, Any]) -> set[str]:
    """All known aliases; scope provider references to avoid collisions between employers."""
    urls = [job[k] for k in ("canonical_url", "source_url", "job_url") if job.get(k)]
    keys = {_url_key(url) for url in urls}
    company = str(job.get("company") or "").strip().casefold()
    ref = str(job.get("source_job_id") or job.get("job_id") or "").strip().casefold()
    if ref:
        scope = company or (urlsplit(urls[0]).netloc.lower() if urls else str(job.get("source") or "").casefold())
        if scope:
            keys.add(f"id:{scope}:{ref}")
        elif not keys:
            keys.add("id:" + ref)
    if not keys:
        role = str(job.get("role") or job.get("job_title") or "").strip().casefold()
        if company and role:
            keys.add(f"text:{company}:{role}")
    return keys


def canonical_job_key(job: dict[str, Any]) -> str:
    url = job.get("canonical_url") or job.get("source_url") or job.get("job_url")
    return _url_key(url) if url else next(iter(job_identity_keys(job)), "")


def _group_jobs(jobs: Iterable[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Merge even when a third record links two previously independent aliases."""
    groups: dict[int, list[dict[str, Any]]] = {}
    owners: dict[str, int] = {}
    for idx, item in enumerate(jobs):
        keys = job_identity_keys(_job_payload(item))
        matches = {owners[key] for key in keys if key in owners}
        owner = min(matches, default=idx)
        group = groups.setdefault(owner, [])
        for other in matches - {owner}:
            for record in groups.pop(other):
                keys.update(job_identity_keys(_job_payload(record)))
                group.append(record)
        group.append(item)
        for key in keys:
            owners[key] = owner
    return list(groups.values())


def _statuses(item: dict[str, Any], job: dict[str, Any]) -> set[str]:
    return {str(s or "").lower() for s in (item.get("status"), job.get("status"), job.get("extraction_status"))}


def _deadline(job: dict[str, Any]) -> date | None:
    value = job.get("closes_at")
    return date.fromisoformat(str(value)) if value else None


def posting_is_open(item: dict[str, Any], *, today: date | None = None) -> bool:
    job = _job_payload(item)
    if _statuses(item, job) & {"expired", "rejected", "withdrawn", "applied", "blocked", "partial"}:
        return False
    try:
        deadline = _deadline(job)
    except ValueError:
        return False
    return deadline is None or deadline >= (today or date.today())


def _select_posting(group: list[dict[str, Any]], excluded: set[str], today: date) -> dict[str, Any] | None:
    candidates = []
    past_deadline = False
    for item in group:
        job = _job_payload(item)
        keys = job_identity_keys(job)
        # Also recognize tracked keys saved before URL normalization and reference scoping.
        ref = job.get("source_job_id") or job.get("job_id")
        if ref:
            keys.add("id:" + str(ref).strip().lower())
        keys.update("url:" + str(job[k]).strip().lower().rstrip("/")
                    for k in ("canonical_url", "source_url", "job_url") if job.get(k))
        if keys & excluded:
            return None
        statuses = _statuses(item, job)
        if statuses & {"applied", "rejected", "withdrawn"}:
            return None
        if not posting_is_open(item, today=today):
            if "expired" in statuses:
                past_deadline = True
            elif job.get("closes_at") and not statuses & {"blocked", "partial"}:
                past_deadline = True
            continue
        candidates.append(job)
    if past_deadline:
        candidates = [job for job in candidates if job.get("closes_at")]
    return max(candidates, key=lambda job: (
        job.get("extraction_status") == "complete", bool(job.get("closes_at")),
        sum(bool(job.get(k)) for k in ("requirements", "responsibilities", "technologies", "location")),
        canonical_job_key(job),
    ), default=None)


def _job_payload(item: dict[str, Any]) -> dict[str, Any]:
    nested = item.get("job_data")
    return dict(nested) if isinstance(nested, dict) else dict(item)


def rank_jobs(
    jobs: Iterable[dict[str, Any]],
    candidate: dict[str, Any] | None = None,
    tracked_keys: set[str] | None = None,
    top: int = 5,
    min_score: int = 0,
    *,
    today: date | None = None,
) -> list[dict[str, Any]]:
    """Score and deduplicate jobs, returning JSON-ready triage records.

    Semantic interpretation remains the responsibility of the application
    agents. This helper only applies the existing deterministic scorer and
    records enough provenance for a later review.
    """
    if top < 1:
        raise ValueError("top must be positive")
    if not 0 <= min_score <= 100:
        raise ValueError("min_score must be between 0 and 100")

    ranked: list[dict[str, Any]] = []
    as_of = today or date.today()
    excluded = tracked_keys or set()
    for group in _group_jobs(jobs):
        payload = _select_posting(group, excluded, as_of)
        if payload is None:
            continue
        score = JobMatchScorer.score_job(payload, candidate=candidate)
        if score.total_score < min_score:
            continue
        ranked.append(
            {
                "job_key": canonical_job_key(payload),
                "company": payload.get("company"),
                "role": payload.get("role") or payload.get("job_title"),
                "location": payload.get("location"),
                "source": payload.get("source"),
                "source_path": payload.get("_source_path"),
                "canonical_url": payload.get("canonical_url") or payload.get("source_url"),
                "source_job_id": payload.get("source_job_id"),
                "score": score.total_score,
                "rating": score.rating,
                "match_breakdown": asdict(score),
                "triage_only": True,
            }
        )
    ranked.sort(key=lambda row: (-int(row["score"]), str(row.get("company") or "").lower(), str(row.get("role") or "").lower()))
    return ranked[:top]


def load_json_jobs(root: Path) -> list[dict[str, Any]]:
    """Load normalized jobs from a directory, ignoring malformed files."""
    jobs: list[dict[str, Any]] = []
    if root.is_file():
        candidates = [root]
    else:
        candidates = sorted(root.rglob("job.json")) if root.exists() else []
    for path in candidates:
        try:
            value = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(value, dict):
            value.setdefault("_source_path", str(path.resolve()))
            jobs.append(value)
    return jobs
