---
document:
  schema_version: 1
  id: expressvpn:document-metadata-standard
  type: policy
  status: active
  created_at: "2026-12-16"
  created_by:
    kind: agent
    name: Codex
    provider: OpenAI
    model: gpt-6-luna
  updated_at: "2026-12-16"
  updated_by:
    kind: agent
    name: Codex
    provider: OpenAI
    model: gpt-6-luna
  canonical_owner: expressvpn
  classification: public
  source_conversation_ids: []
---

# Document metadata policy

For every authored, first-party Markdown document in this repository, use the shared top-level `document:` YAML envelope. This includes initiative artifacts, plans, specifications, ADRs, runbooks, research, reports, reviews, and tickets. Exclude `README.md`, `AGENTS.md`, changelogs, machine-generated output with no editorial owner, vendored/reference material, and Markdown files that act as machine-consumed agent/platform configuration such as skill manifests. Exclude scratch state and files generated only for rendering or builds.

Use the same required fields in every in-scope document:

```yaml
document:
  schema_version: 1
  id: "expressvpn:relative/path"
  type: plan
  status: draft
  created_at: "2026-12-16"
  created_by:
    kind: agent
    name: Codex
    provider: OpenAI
    model: gpt-6-luna
  updated_at: "2026-12-16"
  updated_by:
    kind: agent
    name: Codex
    provider: OpenAI
    model: gpt-6-luna
  canonical_owner: expressvpn
  classification: public
  source_conversation_ids: []
```

Replace the example ID, dates, actors, type, status, and source IDs with the values for the document. `type` is one of `adr`, `architecture`, `decision`, `epic`, `guide`, `initiative`, `other`, `plan`, `policy`, `reference`, `report`, `research`, `review`, `runbook`, `skill`, `spec`, or `ticket`. `status` is one of `draft`, `proposed`, `accepted`, `active`, `blocked`, `completed`, `rejected`, `cancelled`, `superseded`, or `archived`.

Use quoted `YYYY-MM-DD` dates. Actor `kind` is `human`, `agent`, or `unknown`; agent actors require provider and model. Never invent legacy provenance: if there is no recorded creation date, use the earliest Git commit date for the file; if its creator is not verified, set `kind: unknown` and explain that in `name`. Set `source_conversation_ids` to `[]` unless a verified conversation identifier is available. Do not copy prompts, transcripts, credentials, or private user data into frontmatter.

Set `canonical_owner` to this repository's ID in the Meta registry and use its registered `public` classification. When `status` is `superseded`, set `superseded_by`; when it is `archived`, set `archived_at` and `archive_reason`. Update `updated_at` and `updated_by` whenever content or metadata changes.

Preserve any root-level fields required by a workflow or platform; `document.type` is the normalized category and `document.status` is document lifecycle. The portfolio contract is [document-frontmatter-standard.md](https://gitea.maykel.me/Homelab/meta/src/branch/main/docs/document-frontmatter-standard.md).
