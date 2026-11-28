type Json = Record<string, unknown>;

export type SocialParams = {
  action: string;
  /** Canonical opaque entity reference or resolved display name for one conversation. */
  object?: string;
  /** Defaults to one target; cross-target local archive reads require an explicit opt-in. */
  scope?: "target" | "local_archive";
  query?: string;
  target?: string;
  group?: string;
  contact?: string;
  source?: string;
  after?: string;
  before?: string;
  start?: string;
  end?: string;
  since?: string;
  time_start?: string;
  time_end?: string;
  limit?: number;
  mode?: "fuzzy" | "exact";
  semantic?: boolean;
  initial_limit?: number;
  groups?: boolean;
  confirm_incremental?: boolean;
  confirm_embedding?: boolean;
  platform?: "wechat" | "qq";
  kind?: "image" | "video" | "audio" | "file" | "all";
  conversation?: string;
};

export type AsyncRunOptions = {
  cwd?: string;
  input?: string;
  timeoutMs?: number;
  signal?: AbortSignal;
  maxOutputBytes?: number;
};

export type AsyncCommandRunner = (
  command: string,
  args: string[],
  options?: AsyncRunOptions,
) => Promise<unknown>;

export type CommandInvocation = {
  command: string;
  args: string[];
  options: Omit<AsyncRunOptions, "signal">;
  mapResult?: (value: unknown) => unknown;
};

export type SocialSchemaBuilder = {
  String(options?: Json): unknown;
  Integer(options?: Json): unknown;
  Boolean(options?: Json): unknown;
  Optional(schema: unknown): unknown;
  Object(properties: Record<string, unknown>, options?: Json): unknown;
};

export type SocialToolDefinition = {
  name: string;
  label: string;
  description: string;
  parameters: unknown;
  execute(toolCallId: string, params: unknown, signal?: AbortSignal): Promise<unknown>;
};

export type SocialToolDependencies = {
  Type: SocialSchemaBuilder;
  run: AsyncCommandRunner;
  formatResult?: (value: unknown) => unknown;
  wrap?: (definition: SocialToolDefinition) => SocialToolDefinition;
};

export type SocialConfig = { python: string };

const WECHAT_SCRIPT = "<DATA_ROOT>";
const TELEGRAM_SCRIPT = "<DATA_ROOT>";
const QQ_PYTHON = "<DATA_ROOT>";
const QQ_SCRIPT = "<DATA_ROOT>";
const MEDIA_SCRIPT = `${WECHAT_SCRIPT.slice(0, WECHAT_SCRIPT.indexOf("/archives/"))}/scripts/media_export.py`;
const READ_TIMEOUT_MS = 120_000;
// The Python helper's internal target-sync deadline is 300 seconds. Keep the
// outer runner slightly longer so it can preserve the helper's failure stage.
const TARGET_SYNC_TIMEOUT_MS = 360_000;
const MAX_OUTPUT_BYTES = 2 * 1024 * 1024;
const GROUP_SESSION_SCAN_LIMIT = 500;
const WECHAT_ACTIONS = ["status", "health", "directory", "sessions", "contacts", "messages", "search", "indexed-search", "capture", "refresh"] as const;
// The wrapper retains a few maintenance-only compatibility actions, but the
// foreground model only sees the four local-read operations it can use safely.
const WECHAT_MODEL_ACTIONS = ["health", "directory", "messages", "search"] as const;
const QQ_ACTIONS = ["status", "groups", "contacts", "latest", "recent", "search", "semantic_search", "stats", "hydrate_group", "sync-target"] as const;
const TELEGRAM_ACTIONS = ["status", "schema", "stats", "sessions", "messages", "search", "sync-target"] as const;
const MEDIA_KINDS = ["image", "video", "audio", "file", "all"] as const;

function requiredText(value: unknown, label: string): string {
  if (typeof value !== "string" || value.trim() === "") throw new Error(`${label} is required`);
  return value;
}

function pushValue(args: string[], flag: string, value: unknown): void {
  if (value === undefined || value === null || value === "") return;
  args.push(flag, String(value));
}

function boundedLimit(value: unknown, fallback: number, maximum: number, action: string): number {
  const limit = value === undefined ? fallback : value;
  if (!Number.isInteger(limit) || Number(limit) < 1 || Number(limit) > maximum) {
    throw new Error(`${action} limit must be an integer from 1 to ${maximum}`);
  }
  return Number(limit);
}

function commonOptions(timeoutMs = READ_TIMEOUT_MS): Omit<AsyncRunOptions, "signal"> {
  return { timeoutMs, maxOutputBytes: MAX_OUTPUT_BYTES };
}

function asParams(params: unknown): SocialParams {
  if (!params || typeof params !== "object") throw new Error("social tool parameters must be an object");
  return params as SocialParams;
}

function targetFor(params: SocialParams) { return params.object?.trim() || params.target?.trim(); }
function timeStart(params: SocialParams) { return params.time_start ?? params.after ?? params.start ?? params.since; }
function timeEnd(params: SocialParams) { return params.time_end ?? params.before ?? params.end; }

function requireSearchScope(params: SocialParams, action: string, target?: string) {
  if (target) {
    if (params.scope === "local_archive") throw new Error(`${action} cannot combine an explicit object with scope=local_archive`);
    return;
  }
  if (params.scope !== "local_archive") throw new Error(`${action} requires one explicit object; set scope=local_archive only for an intentional cross-target local search`);
}

function normalizedQqParams(params: SocialParams): SocialParams {
  if (!params.object?.trim()) return params;
  if (params.group || params.contact) throw new Error("QQ object cannot be combined with group or contact");
  if (params.object.startsWith("qq-group-")) return { ...params, group: params.object };
  if (params.object.startsWith("qq-c2c-")) return { ...params, contact: params.object };
  throw new Error("QQ object must be a group/contact entityRef; resolve an ambiguous display name with groups or contacts first");
}

export function buildWechatInvocation(params: SocialParams, python: string): CommandInvocation {
  const allowed = new Set<string>(WECHAT_ACTIONS);
  if (!allowed.has(params.action)) throw new Error(`unsupported WeChat action: ${params.action}`);
  const action = params.action;
  const target = targetFor(params);
  const args = [WECHAT_SCRIPT, action];

  switch (params.action) {
    case "health":
      break;
    case "sessions":
      pushValue(args, "--limit", boundedLimit(params.limit, 20, 200, "sessions"));
      break;
    case "directory":
      pushValue(args, "--limit", boundedLimit(params.limit, 100, 500, "directory"));
      break;
    case "contacts":
      // The production directory owns identifier resolution.  Do not query
      // the legacy source directly, which can return raw wxid values.  Query
      // resolution happens in the D: entity directory before the limit.
      if (params.query?.trim()) args.push(params.query.trim());
      if (params.groups === true) args.push("--entity-type", "group");
      else if (params.groups === false) args.push("--entity-type", "contact");
      pushValue(args, "--limit", boundedLimit(params.limit, 100, 500, "contacts"));
      args[1] = "directory";
      break;
    case "messages":
      args.push(requiredText(target, "messages object"));
      pushValue(args, "--limit", boundedLimit(params.limit, 100, 500, "messages"));
      pushValue(args, "--after", timeStart(params));
      // Kept for direct-wrapper compatibility; the model-facing schema uses time_start.
      if (params.start !== undefined && params.time_start === undefined) pushValue(args, "--start", params.start);
      pushValue(args, "--end", timeEnd(params));
      break;
    case "search":
      args.push(requiredText(params.query, "search query"));
      requireSearchScope(params, "search", target);
      pushValue(args, "--chat", target);
      // The D: index path is deterministic and handles archive-only reads.
      // The legacy source search has inconsistent ordering metadata.
      args[1] = "indexed-search";
      pushValue(args, "--mode", params.mode ?? "fuzzy");
      if (params.semantic === true) args.push("--semantic");
      pushValue(args, "--limit", boundedLimit(params.limit, 20, 200, "search"));
      pushValue(args, "--start", timeStart(params));
      pushValue(args, "--end", timeEnd(params));
      break;
    case "indexed-search":
      args.push(requiredText(params.query, "indexed-search query"));
      requireSearchScope(params, "indexed-search", target);
      pushValue(args, "--chat", target);
      pushValue(args, "--mode", params.mode ?? "fuzzy");
      if (params.semantic === true) args.push("--semantic");
      pushValue(args, "--limit", boundedLimit(params.limit, 20, 200, "indexed-search"));
      break;
    case "capture":
      if (params.confirm_incremental !== true) throw new Error("capture requires confirm_incremental=true");
      // Capture only the maintained local watchlist.  A model never needs to
      // supply raw source IDs: subsequent reads use directory entityRef values.
      break;
    case "refresh":
      if (params.confirm_incremental !== true) throw new Error("refresh requires confirm_incremental=true");
      break;
  }

  return {
    command: python,
    args,
    options: commonOptions(params.action === "capture" || params.action === "refresh" ? TARGET_SYNC_TIMEOUT_MS : READ_TIMEOUT_MS),
  };
}

export function buildQqInvocation(params: SocialParams): CommandInvocation {
  params = normalizedQqParams(params);
  const allowed = new Set<string>(QQ_ACTIONS);
  if (!allowed.has(params.action)) throw new Error(`unsupported QQ action: ${params.action}`);
  if (params.action === "search") {
    requiredText(params.query, "search query");
    requireSearchScope(params, "search", params.group ?? params.contact);
  }
  if (params.action === "semantic_search") {
    if (params.confirm_embedding !== true) throw new Error("semantic_search requires confirm_embedding=true");
    requiredText(params.query, "semantic_search query");
    requireSearchScope(params, "semantic_search", params.group ?? params.contact);
  }
  if (params.action === "stats") requireSearchScope(params, "stats", params.group ?? params.contact);
  if (params.action === "groups") requiredText(params.query, "groups query");
  if (params.action === "latest" && Boolean(params.group?.trim()) === Boolean(params.contact?.trim())) {
    throw new Error("latest requires exactly one explicit group or contact");
  }
  if (params.action === "recent" && !params.group?.trim() && !params.contact?.trim()) {
    throw new Error("recent requires one explicit group or contact");
  }
  if (params.action === "hydrate_group") requiredText(params.group, "hydrate_group group");
  if (params.action === "sync-target" && params.confirm_incremental !== true) {
    throw new Error("sync-target requires confirm_incremental=true");
  }
  if (params.action === "sync-target" && Boolean(params.group?.trim()) === Boolean(params.contact?.trim())) {
    throw new Error("sync-target requires exactly one explicit group or contact");
  }

  const limits: Partial<Record<SocialParams["action"], [number, number]>> = {
    latest: [20, 50],
    recent: [50, 500],
    search: [30, 200],
    semantic_search: [10, 50],
    hydrate_group: [100, 500],
    "sync-target": [100, 500],
  };

  const args = [QQ_SCRIPT, params.action];
  const keysByAction: Record<string, Array<keyof SocialParams>> = {
    status: [],
    groups: ["query"],
    contacts: ["query"],
    latest: ["group", "contact", "after", "before", "limit"],
    recent: ["group", "contact", "source", "after", "before", "limit"],
    search: ["query", "group", "contact", "source", "after", "before", "limit"],
    semantic_search: ["query", "group", "contact", "limit"],
    stats: ["group", "contact", "source"],
    hydrate_group: ["group", "after", "before", "limit"],
    "sync-target": ["group", "contact", "after", "before", "limit"],
  };
  const invocationParams = { ...params, after: timeStart(params), before: timeEnd(params) };
  for (const key of keysByAction[params.action]) {
    if (key === "limit") {
      const [fallback, maximum] = limits[params.action]!;
      pushValue(args, "--limit", boundedLimit(invocationParams.limit, fallback, maximum, params.action));
    } else if (invocationParams[key] !== undefined) {
      pushValue(args, `--${key}`, invocationParams[key]);
    }
  }
  if (params.action === "sync-target") args.push("--confirm-target-sync", "--timeout", "300");
  if (params.action === "search" && params.semantic === true) args.push("--semantic");
  if (params.action === "semantic_search") args.push("--allow-external-embedding");

  return {
    command: QQ_PYTHON,
    args,
    options: commonOptions(params.action === "sync-target" ? TARGET_SYNC_TIMEOUT_MS : READ_TIMEOUT_MS),
  };
}

export function buildTelegramInvocation(params: SocialParams, python: string): CommandInvocation {
  const allowed = new Set<string>(TELEGRAM_ACTIONS);
  if (!allowed.has(params.action)) throw new Error(`unsupported Telegram action: ${params.action}`);
  const args = [TELEGRAM_SCRIPT, params.action];
  const target = targetFor(params);

  switch (params.action) {
    case "sessions":
      pushValue(args, "--query", params.query);
      if (params.groups === true) args.push("--groups");
      pushValue(args, "--limit", boundedLimit(params.limit, 100, 500, "sessions"));
      break;
    case "messages":
      args.push(requiredText(target, "messages object"));
      pushValue(args, "--limit", boundedLimit(params.limit, 100, 500, "messages"));
      // Telegram's --after is a message-id cursor. The public time_start field
      // must map to --start so ISO time windows retain their documented meaning.
      pushValue(args, "--start", timeStart(params));
      pushValue(args, "--end", timeEnd(params));
      break;
    case "search":
      args.push(requiredText(params.query, "search query"));
      requireSearchScope(params, "search", target);
      pushValue(args, "--chat", target);
      pushValue(args, "--limit", boundedLimit(params.limit, 30, 200, "search"));
      pushValue(args, "--start", timeStart(params));
      pushValue(args, "--end", timeEnd(params));
      break;
    case "sync-target":
      args.push(requiredText(target, "sync-target object"));
      if (params.confirm_incremental !== true) throw new Error("sync-target requires confirm_incremental=true");
      if (params.initial_limit !== undefined) {
        pushValue(args, "--initial-limit", boundedLimit(params.initial_limit, 1000, 1000, "sync-target initial_limit"));
      }
      pushValue(args, "--since", params.since);
      args.push("--confirm-target-sync");
      break;
  }

  return {
    command: python,
    args,
    options: commonOptions(params.action === "sync-target" ? TARGET_SYNC_TIMEOUT_MS : READ_TIMEOUT_MS),
  };
}

export function buildMediaInvocation(params: SocialParams, python: string): CommandInvocation {
  const platform = params.platform;
  if (platform !== "wechat" && platform !== "qq") throw new Error("social_media platform must be wechat or qq");
  const conversation = requiredText(params.conversation ?? targetFor(params), "social_media conversation");
  const kind = requiredText(params.kind, "social_media kind");
  if (!(MEDIA_KINDS as readonly string[]).includes(kind)) throw new Error("social_media kind must be image/video/audio/file/all");
  const command = platform === "wechat" && kind === "image" ? "wechat-images" : platform === "wechat" ? "wechat-media" : "qq-media";
  const args = [MEDIA_SCRIPT, command, conversation, "--kind", kind, "--limit", String(boundedLimit(params.limit, 10, 50, "social_media"))];
  pushValue(args, "--since", timeStart(params));
  pushValue(args, "--until", timeEnd(params));
  return { command: python, args, options: { timeoutMs: 240_000, maxOutputBytes: MAX_OUTPUT_BYTES } };
}

function defaultFormatResult(value: unknown): unknown {
  return { content: [{ type: "text" as const, text: JSON.stringify(value, null, 2) }] };
}

function object(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value) ? value as Record<string, unknown> : {};
}

function socialEnvelope(network: "wechat" | "qq" | "telegram", params: SocialParams, raw: unknown, durationMs: number) {
  const body = object(raw);
  const target = params.group ?? params.contact ?? targetFor(params);
  const sync = (network === "qq" && params.action === "sync-target") || (network === "telegram" && params.action === "sync-target")
    || (network === "wechat" && ["capture", "refresh"].includes(params.action));
  const localRead = network === "qq" && params.action === "hydrate_group";
  const externalEmbedding = network === "qq" && params.action === "semantic_search";
  const staleValue = body.archiveStale ?? body.stale;
  const lastSyncedAt = body.lastSync ?? body.lastRefresh ?? body.lastIndexedAt ?? body.last_indexed_at;
  const archiveUpdatedAt = body.archiveUpdatedAt ?? body.lastRefresh ?? body.lastIndexedAt ?? body.last_indexed_at;
  const operation = {
    source: network,
    query_scope: {
      action: params.action, scope: params.scope ?? (target ? "target" : "local_archive"),
      target: target ?? (network === "wechat" && sync ? "maintained-watchlist" : undefined),
      group: params.group,
      contact: params.contact,
      time_window: { after: timeStart(params), before: timeEnd(params) },
      limit: params.limit,
    },
    sync_scope: sync ? {
      mode: network === "qq" || network === "telegram" ? "targeted" : "maintained-watchlist",
      target: target ?? "maintained-watchlist",
      account_wide: false,
    } : undefined,
    local_read_only: localRead,
    external_embedding: externalEmbedding,
    wrote: body.archiveContentWritten ?? body.wrote ?? sync,
    sync_state_written: body.syncStateWritten ?? undefined,
    sync_state_stale: body.syncStateStale ?? undefined,
    last_synced_at: lastSyncedAt,
    archive_updated_at: archiveUpdatedAt,
    // Missing metadata is unknown, never evidence that an archive is fresh.
    stale: staleValue ?? null,
    freshness: staleValue === true ? "stale" : staleValue === false ? "fresh" : "unknown",
    duration_ms: durationMs,
    failure_stage: body.failureStage ?? undefined,
  };
  return { ok: body.ok !== false, operation, data: raw };
}

function socialSchemas(Type: SocialSchemaBuilder) {
  const optionalString = () => Type.Optional(Type.String());
  const limit = Type.Optional(Type.Integer({ minimum: 1, maximum: 500 }));
  const confirm = Type.Optional(Type.Boolean());
  return {
    wechat: Type.Object({
      action: Type.String({ enum: [...WECHAT_MODEL_ACTIONS] }), object: optionalString(), scope: Type.Optional(Type.String({ enum: ["target", "local_archive"] })), query: optionalString(),
      time_start: optionalString(), time_end: optionalString(), limit, mode: Type.Optional(Type.String({ enum: ["fuzzy", "exact"] })),
      semantic: Type.Optional(Type.Boolean()),
      groups: Type.Optional(Type.Boolean()), confirm_incremental: confirm,
    }),
    qq: Type.Object({
      action: Type.String({ enum: [...QQ_ACTIONS] }), object: optionalString(), scope: Type.Optional(Type.String({ enum: ["target", "local_archive"] })), query: optionalString(),
      time_start: optionalString(), time_end: optionalString(), limit,
      semantic: Type.Optional(Type.Boolean()),
      confirm_incremental: confirm,
    }),
    telegram: Type.Object({
      action: Type.String({ enum: [...TELEGRAM_ACTIONS] }), object: optionalString(), scope: Type.Optional(Type.String({ enum: ["target", "local_archive"] })), query: optionalString(),
      time_start: optionalString(), time_end: optionalString(), limit,
      groups: Type.Optional(Type.Boolean()), confirm_incremental: confirm,
    }),
    media: Type.Object({
      platform: Type.String({ enum: ["wechat", "qq"] }),
      conversation: Type.String(),
      kind: Type.String({ enum: [...MEDIA_KINDS] }),
      time_start: optionalString(), time_end: optionalString(), limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 50 })),
    }),
  };
}

export function createSocialTools(config: SocialConfig, dependencies: SocialToolDependencies): SocialToolDefinition[] {
  const { Type, run } = dependencies;
  const formatResult = dependencies.formatResult ?? defaultFormatResult;
  const wrap = dependencies.wrap ?? ((tool: SocialToolDefinition) => tool);
  const schemas = socialSchemas(Type);
  const definition = (
    metadata: Omit<SocialToolDefinition, "execute">,
    build: (params: SocialParams) => CommandInvocation,
  ): SocialToolDefinition => wrap({
    ...metadata,
    async execute(_toolCallId, rawParams, signal) {
      const invocation = build(asParams(rawParams));
      const startedAt = Date.now();
      const rawValue = await run(invocation.command, invocation.args, { ...invocation.options, signal });
      const value = invocation.mapResult ? invocation.mapResult(rawValue) : rawValue;
      const network = metadata.name === "social_wechat" ? "wechat" : metadata.name === "social_qq" ? "qq" : metadata.name === "social_telegram" ? "telegram" : "media";
      if (network === "media") {
        const valueObject = object(rawValue);
        const platform = asParams(rawParams).platform ?? "unknown";
        return formatResult({
          ok: valueObject.ok !== false,
          operation: {
            source: platform,
            action: "media_export",
            query_scope: { scope: "target", target: asParams(rawParams).conversation, media_kind: asParams(rawParams).kind ?? "all", time_window: { after: timeStart(asParams(rawParams)), before: timeEnd(asParams(rawParams)) }, limit: asParams(rawParams).limit },
            wrote: false, stale: null, freshness: "unknown", duration_ms: Date.now() - startedAt,
          },
          data: rawValue,
        });
      }
      return formatResult(socialEnvelope(network, asParams(rawParams), value, Date.now() - startedAt));
    },
  });

  return [
    definition({
      name: "social_wechat", label: "WeChat archive",
      description: "Local WeChat archive. object accepts an entity reference or a unique display name; use directory only for ambiguity. messages and search read the D: archive for that one object; cross-chat search requires scope=local_archive. time_start/time_end narrow history. health reports maintained-index coverage.",
      parameters: schemas.wechat,
    }, (params) => buildWechatInvocation(params, config.python)),
    definition({
      name: "social_qq", label: "QQ archive",
      description: "Local QQ archive. Resolve a group with groups or a contact with contacts, then pass its opaque entity reference as object. Use latest for newest readable messages and freshness from one conversation. search is local and cheap; semantic_search is an evidence-only recall over indexed messages and sends the query to SiliconFlow only with confirm_embedding=true. Neither search creates graph relations. Cross-chat search requires scope=local_archive. hydrate_group is local read only. sync-target writes resumable incremental data for exactly one object and requires confirm_incremental. Foreground access has no account-wide refresh.",
      parameters: schemas.qq,
    }, buildQqInvocation),
    definition({
      name: "social_telegram", label: "Telegram archive",
      description: "Local Telegram archive. Resolve a chat with sessions, then pass its object reference. Queries default to that one chat; cross-chat search requires scope=local_archive. time_start/time_end narrow history. Missing freshness metadata means unknown, not fresh. sync-target updates exactly one object and requires confirm_incremental. Account-wide synchronization is unavailable.",
      parameters: schemas.telegram,
    }, (params) => buildTelegramInvocation(params, config.python)),
    definition({
      name: "social_media", label: "Conversation media",
      description: "On-demand media export for exactly one resolved WeChat or QQ conversation. Text tools never export media automatically. Choose kind=image/video/audio/file/all; use time_start/time_end and limit to keep the result bounded. Returns local paths and metadata; an empty result explains whether the conversation had no matching media or the source file is not available.",
      parameters: schemas.media,
    }, (params) => buildMediaInvocation(params, config.python)),
  ];
}
