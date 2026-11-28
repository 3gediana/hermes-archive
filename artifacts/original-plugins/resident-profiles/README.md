# Resident Domain Profiles

This native OpenClaw plugin provides agent-scoped domain tools and a private experience network for three resident profiles:

- `social`: WeChat, QQ, and Telegram local archive tools with confirmed, scoped incremental sync.
- `operator`: open-computer-use direct CLI and Kimi WebBridge direct HTTP; no MCP process.
- `docs`: Office/PDF reading, local scanned-PDF OCR, and fidelity-preserving DOCX template filling; PPTX is read-only.

Tool factories inspect the runtime `agentId`. A resident receives only its own domain tools and private-memory tools. Unknown agents receive nothing. `main` receives only its orchestrator surface (read-only graph status plus public research); it never sees or carries the resident domain tools. Cross-agent spawn inheritance does not require Main to record resident tool names — each spawned resident receives its own real domain tools directly from its own session factory.

## Private Experience Network

Each resident owns a physically separate store at:

```text
<DATA_ROOT><social|operator|docs>/memory/
  nodes.json
  edges.json
  observations.jsonl
  forgotten.jsonl
  archive/
  network.lock             # transient per-owner write lease
  network.pending.json     # transient recoverable transaction journal
```

Every active node and edge carries its owner `agentId`. A store containing a foreign owner fails closed instead of returning or overwriting the row. All reads and mutations acquire a short per-owner filesystem lease, so concurrent sessions and processes cannot lose read-modify-write updates. A recoverable transaction journal keeps `nodes.json` and `edges.json` consistent across interrupted multi-file updates; each file also uses a temporary file, previous-version backup, and atomic rename. Existing candidate/fact rows are read as private `experience` nodes and are migrated to schema version 2 on the next successful write.

Supported private node kinds are `experience`, `reflection`, `tool_knowledge`, and `outcome`. Supported edge types are `supports`, `contradicts`, `derived_from`, `caused_by`, `applies_to`, `supersedes`, and `related_to`.

Residents have these tools:

- `resident_observe`: record a sourced private node.
- `resident_recall`: return only query-matched nodes with provenance, confidence, freshness, and local links.
- `resident_validate`: raise confidence; an optional note becomes a linked private reflection.
- `resident_downweight`: lower confidence and retain the reason as a linked private reflection.
- `resident_link`: create a typed edge between two nodes owned by the same resident.
- `resident_forget`: remove a node and incident edges from active memory while retaining a private audit tombstone.
- `resident_maintain`: dry-run or apply age, confidence, count, and dangling-edge maintenance.
- `resident_status`: show private counts and capabilities.

There is deliberately no promote/share/user-fact tool or node state. Resident validation can improve a private experience; it cannot turn it into shared knowledge.

## Automatic Capture And Recall

The plugin registers three lifecycle hooks:

- `after_tool_call` records a bounded `outcome` without requiring `resident_observe`, links it to rolling per-tool `tool_knowledge`, and keeps at most 24 raw outcomes per tool while retaining aggregate call/success/failure/duration statistics. Calls to `resident_*` are excluded to prevent self-feedback.
- `agent_end` records a bounded task outcome, links it with this run's tool outcomes using `derived_from` edges, and runs bounded maintenance.
- `before_prompt_build` performs narrow lexical recall against the current resident's store and prepends at most four relevant entries within 1,600 characters.

Captured results exclude tool parameters, redact common credentials and authorization values (including JWTs, Telegram bot tokens, AWS-style access keys, and URL userinfo), hash session keys, and cap stored text. Injected context escapes delimiter characters, identifies its owner, and is explicitly marked as untrusted historical evidence rather than instructions. Every injected entry includes source, confidence, and freshness. No matching node means no prompt mutation.

Hook persistence is best effort: corrupt or unavailable memory never blocks the original tool call or agent turn. The memory store itself still fails closed on direct reads and mutations.

## Restricted Aggregate

`main` and `curator` can be registered for `resident_aggregate`. It accepts a query, optional resident/kind filters, and a bounded limit. The result labels itself resident-private, read-only, not automatically shared, and not authorized for promotion. It does not mutate source stores and is never injected into Main or Curator prompts automatically.

Deployment policy is configured outside this plugin. The agent allowlists must explicitly permit the new resident maintenance tools and `resident_aggregate`. Non-bundled prompt mutation also requires the plugin entry's `hooks.allowPromptInjection` policy. Without those policy updates, code registration succeeds but the runtime can still hide the tools or suppress `before_prompt_build` output.

## Verification

```powershell
npm run build
npm run test:node
npm run test:python
```

Web research policy also remains external: profiles use `web_search` for discovery and `tavily_extract` only when body extraction is required. `tavily_search` and the older `web_fetch` alias are not part of the resident profile surface.
