from __future__ import annotations

import io
import os
from dataclasses import replace
from typing import Any
import zipfile

from job_application_agents.plugins.base import DocumentSinkPlugin, SinkResult, registry
from job_application_agents.config import load_storage_config
from job_application_agents.job_search.ranking import posting_is_open

from .client import NotionClient
from .firestore import FirestoreNotionJobRepository
from .models import NotionCardPayload, NotionFileRef, NotionSyncJob

DEFAULT_DATABASE_ID = "3c7ac433-f81d-80bd-959d-ecfeba5f8ffe"


class NotionPlugin(DocumentSinkPlugin):
    """Notion tracking and document hosting plugin."""

    def __init__(
        self,
        token: str | None = None,
        database_id: str | None = None,
        client: NotionClient | None = None,
    ):
        self._token = token
        configured_database_id = None
        if database_id is None and not os.environ.get("NOTION_DATABASE_ID"):
            configured_database_id = load_storage_config().notion_database_id
        self._database_id = (
            database_id
            or os.environ.get("NOTION_DATABASE_ID")
            or configured_database_id
        )
        self._client = client

    @property
    def name(self) -> str:
        return "notion"

    def get_token(self) -> str | None:
        return self._token or os.environ.get("NOTION_TOKEN")

    def is_enabled(self) -> bool:
        return bool(self.get_token())

    def _get_client(self) -> NotionClient:
        if self._client:
            return self._client
        token = self.get_token()
        if not token:
            raise RuntimeError("Notion token is not configured (set NOTION_TOKEN)")
        self._client = NotionClient(token=token)
        return self._client

    def _create_source_zip(self, sources: dict[str, str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for filename, content in sorted(sources.items()):
                zf.writestr(filename, content)
        return buf.getvalue()

    @staticmethod
    def _opening_card(job: dict[str, Any]) -> NotionCardPayload:
        company = job.get("company") or ""
        role = job.get("role") or job.get("job_title") or ""
        return NotionCardPayload(
            application_title=f"{company} — {role}",
            company=company,
            role=role,
            location=job.get("location") or "",
            work_model=job.get("work_model") or "Unspecified",
            source=job.get("source") or "Other ATS",
            job_url=job.get("canonical_url") or job.get("source_url") or job.get("job_url") or job.get("url"),
            source_job_id=job.get("source_job_id") or job.get("job_id") or "",
            current_version="",
        )

    def publish_opening(
        self, job: dict[str, Any], *, match_score: int | None = None,
    ) -> dict[str, str]:
        """Publish a staged opening once and return the confirmed Notion page."""
        if not self._database_id:
            raise ValueError("Configure notion_database_id or NOTION_DATABASE_ID for the target board")
        for field in ("company", "role", "job_title", "canonical_url", "source_url", "job_url", "url",
                      "source_job_id", "job_id", "location", "work_model", "source", "employment_type", "closes_at"):
            if job.get(field) is not None and not isinstance(job[field], str):
                raise ValueError(f"{field} must be a string")
        instructions = job.get("application_instructions", [])
        if not isinstance(instructions, list) or not all(isinstance(item, str) for item in instructions):
            raise ValueError("application_instructions must be a list of strings")
        payload = self._opening_card(job)
        if job.get("extraction_status") != "complete" or not posting_is_open(job):
            raise ValueError("Select a completely extracted, open posting")
        if not (payload.company and payload.role and (payload.job_url or payload.source_job_id)):
            raise ValueError("A staged opening needs company, role and a posting URL or source job ID")
        details = []
        if job.get("employment_type"):
            details.append(job["employment_type"])
        if job.get("closes_at"):
            details.append(f"Application deadline: {job['closes_at']}")
        details.extend(instructions)
        payload = replace(payload, match_score=match_score, job_summary_text="\n\n".join(details))
        client = self._get_client()
        with client.local_publish_lock(self._database_id):
            page, created = client.find_or_create_card(self._database_id, payload, job.get("source_url"))
        receipt = client.confirm_page(self._database_id, page)
        return {"action": "created" if created else "existing", **receipt}

    def on_application_saved(
        self,
        user_id: str,
        application_id: str,
        application_data: dict[str, Any],
        version_data: dict[str, Any],
        files: dict[str, bytes] | None = None,
        database_id: str | None = None,
        sync_documents: bool = True,
    ) -> SinkResult:
        if not self.is_enabled():
            return SinkResult(plugin_name=self.name, status="SKIPPED", details={"reason": "NOTION_TOKEN not set"})

        target_database_id = (
            database_id
            or application_data.get("notion_database_id")
            or self._database_id
            or DEFAULT_DATABASE_ID
        )

        client = self._get_client()
        # Older boards predate the stable Application ID property. Updating the
        # schema once makes webhook-to-Firestore identity resolution reliable.
        client.ensure_database_properties(target_database_id)
        version = version_data.get("version", "v001") if sync_documents else ""
        file_map = (files or {}) if sync_documents else {}

        # 1. Upload files
        uploaded_docs: dict[str, dict[str, Any]] = {}
        resume_file_id: str | None = None
        letter_file_id: str | None = None
        zip_file_id: str | None = None

        if "resume.pdf" in file_map:
            pdf_bytes = file_map["resume.pdf"]
            resume_file_id = client.upload_file("resume.pdf", "application/pdf", pdf_bytes)
            uploaded_docs["resume.pdf"] = {
                "filename": "resume.pdf",
                "content_type": "application/pdf",
                "file_id": resume_file_id,
                "bytes": len(pdf_bytes),
                "sink": "notion",
            }

        if "motivation-letter.pdf" in file_map:
            letter_bytes = file_map["motivation-letter.pdf"]
            letter_file_id = client.upload_file("motivation-letter.pdf", "application/pdf", letter_bytes)
            uploaded_docs["motivation-letter.pdf"] = {
                "filename": "motivation-letter.pdf",
                "content_type": "application/pdf",
                "file_id": letter_file_id,
                "bytes": len(letter_bytes),
                "sink": "notion",
            }

        # Source ZIP
        sources = version_data.get("sources", {}) if sync_documents else {}
        if sources:
            zip_bytes = self._create_source_zip(sources)
            zip_filename = f"{application_id}-{version}-sources.zip"
            zip_file_id = client.upload_file(zip_filename, "application/zip", zip_bytes)
            uploaded_docs[zip_filename] = {
                "filename": zip_filename,
                "content_type": "application/zip",
                "file_id": zip_file_id,
                "bytes": len(zip_bytes),
                "sink": "notion",
            }
        else:
            zip_filename = "sources.zip"

        # Screenshot
        screenshot_file_id: str | None = None
        for s_name in ("screenshot.png", "submission-success.png", "submission-confirmation.png", "apply-preview.png", "pre-submit.png"):
            if s_name in file_map:
                s_bytes = file_map[s_name]
                screenshot_file_id = client.upload_file(s_name, "image/png", s_bytes)
                uploaded_docs[s_name] = {
                    "filename": s_name,
                    "content_type": "image/png",
                    "file_id": screenshot_file_id,
                    "bytes": len(s_bytes),
                    "sink": "notion",
                }
                break

        # 2. Build Card Payload
        job = {
            **application_data,
            **(application_data.get("job") or {}),
            **{key: value for key, value in (version_data.get("job") or {}).items() if value is not None},
        }
        opening = self._opening_card(job)
        match = version_data.get("match", {}) or application_data.get("match", {})

        # Match Score & Breakdown
        match_score = version_data.get("match_score")
        if match_score is None:
            match_score = application_data.get("match_score")
        match_breakdown = version_data.get("match_breakdown") or application_data.get("match_breakdown")

        payload = replace(
            opening,
            application_title=application_data.get("title") or opening.application_title,
            status=application_data.get("status", "TO_APPLY"),
            source_job_id=opening.source_job_id or application_data.get("job_id_or_hash") or "",
            current_version=version,
            generated_at=version_data.get("generated_at") or version_data.get("created_at") or application_data.get("updated_at"),
            applied_at=application_data.get("applied_at"),
            next_action_at=application_data.get("next_action_at"),
            local_bundle_path=application_data.get("local_path"),
            match_summary=application_data.get("match_summary") or match.get("summary") or match.get("rationale"),
            match_score=match_score,
            match_breakdown=match_breakdown,
            notes=application_data.get("notes"),
            job_summary_text=job.get("summary", ""),
            requirements_text="\n".join(job.get("requirements", [])) if isinstance(job.get("requirements"), list) else str(job.get("requirements", "")),
            match_analysis_text=match.get("analysis") or match.get("rationale") or "",
            gaps_text="\n".join(match.get("gaps", [])) if isinstance(match.get("gaps"), list) else str(match.get("gaps", "")),
            application_id=application_id,
        )


        # 3. Create or Update Card
        page_id = application_data.get("notion_page_id")
        if page_id:
            page = {"id": page_id}
            client.confirm_page(target_database_id, page)
            created = False
        else:
            page, created = client.find_or_create_card(
                target_database_id, payload, job.get("source_url"),
                resume_file_id=resume_file_id,
                letter_file_id=letter_file_id,
                zip_file_id=zip_file_id,
                zip_filename=zip_filename,
                screenshot_file_id=screenshot_file_id,
            )
        if not created:
            page_id = page["id"]
            if sync_documents:
                client.update_card_documents(
                    page_id=page_id,
                    version=version,
                    resume_file_id=resume_file_id,
                    letter_file_id=letter_file_id,
                    zip_file_id=zip_file_id,
                    zip_filename=zip_filename,
                    screenshot_file_id=screenshot_file_id,
                )
            page = client.update_card_properties(page_id, payload, preserve_workflow=True)
        receipt = client.confirm_page(target_database_id, page)
        return SinkResult(
            plugin_name=self.name,
            status="OK",
            details={
                **receipt,
                "documents": uploaded_docs,
            },
        )

    def on_application_deleted(
        self,
        user_id: str,
        application_id: str,
        metadata: dict[str, Any] | None = None,
    ) -> SinkResult:
        if not self.is_enabled():
            return SinkResult(plugin_name=self.name, status="SKIPPED")
        page_id = (metadata or {}).get("notion_page_id")
        if not page_id:
            return SinkResult(plugin_name=self.name, status="SKIPPED", details={"reason": "no notion_page_id"})
        client = self._get_client()
        client.archive_card(page_id)
        return SinkResult(plugin_name=self.name, status="OK", details={"archived_page_id": page_id})


# Auto-register Notion plugin in global registry
registry.register(NotionPlugin())

__all__ = [
    "DEFAULT_DATABASE_ID",
    "FirestoreNotionJobRepository",
    "NotionCardPayload",
    "NotionClient",
    "NotionFileRef",
    "NotionPlugin",
    "NotionSyncJob",
]
