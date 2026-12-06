---
name: sync-job-pipeline-view
description: Publish a one-way Notion view of ranked public jobs and tracked applications from local or Firestore state. Use when the user wants a glanceable pipeline view in Notion. Never make Notion the source of truth or sync changes back automatically.
---

# Sync Job Pipeline View

1. In Codex, use the authenticated Notion MCP connection and resolve the target
   Job Applications database. OAuth login in the browser authorizes this path.
   The standalone REST command reads a separate `NOTION_TOKEN` and the target
   `NOTION_DATABASE_ID` or `notion_database_id` configuration.
2. Publish the user's explicit selection when provided. For a ranked view, read
   ranked jobs and tracked applications from the current local/Firestore
   manifests. Include jobs above score 60 by default plus tracked applications.
   Support `--all` and `--min-score N` for the view. For staged files the REST
   command is `python3 scripts/publish_jobs.py path/to/job.json [more paths...]`.
   Use `--all` with that command only when the user requests the full staging set.
   The command serializes independent publishers running under the same local
   user. Run a batch from one host at a time for a shared board.
3. Before creating a page, check the board for its stable application ID,
   employer and posting reference, and known posting URLs. Reuse an existing
   page. Report ambiguous matches for review. Keep briefing content write-once.
4. Never rank, tailor, submit, or alter local records. A `--rebuild` request
   is required before replacing an existing briefing page.
5. Read each page back from the target board and return its confirmed ID and
   URL with the outcome. On a partial failure, report the affected rows and
   repeat the lookup before retrying them.

This complements `$notion-track-application`, which owns application document
attachments and lifecycle synchronization.
