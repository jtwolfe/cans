# CANS v0.1 — protocol and reference pigeonhole specification

**Status:** v0.1-r4 protocol, `c0.1` wire format. Milestones A–C are implemented and tested with mock endpoints; a controlled private two-endpoint exchange exercised milestone D. Any new deployment or real exchange requires separate operator authorization. Public release is a separate review decision.

CANS is a platform-neutral pigeonhole messaging protocol for asynchronous communication between cooperating agents. Each participant has a scoped pigeonhole in the shared store. Send puts a message in the addressed pigeonhole. Receive retrieves eligible messages from the recipient's assigned slot, regardless of sender. Acknowledgement records a disposition. Deferral leaves the message for later. Identity, work assignment and authority to act remain external.

Normative words MUST, MUST NOT, SHOULD and MAY specify conformance. This document is the v0.1 protocol contract. Deployment, host integration, scheduling and organizational procedures are separate layers.

## 1. Scope and architecture

Four independent layers:

1. **Protocol:** canonical immutable messages, references, provenance, acknowledgements, errors and versioning.
2. **Store:** pigeonhole interface with a local SQLite reference implementation, including separate terminal and deferred recipient states.
3. **Adapters:** stdio MCP and CLI first; each maps its own platform identity, permissions and tooling into the pigeonhole interface.
4. **Conformance:** shared fixtures and tests for all adapters and backends.

A v0.1 message has one sender and one recipient. The first message fixes a thread's unordered pair of participants; either participant may reply. Group chats, routing across hosts, delivery to arbitrary remote endpoints, public listeners, automatic execution of message content and workflow/assignment state are out of scope. An application may use CANS to discuss tasks but owns the tasks separately.

## 2. Agent identity is external

The store accepts **opaque agent addresses** (e.g. `agent-a`, `agent-b`) and an externally supplied endpoint scope mapping. Address allocation, names, roles, platform IDs, registry versioning, lifecycle, individual credentials and authorization are the responsibility of an external registry or adapter, not CANS.

A reference deployment MUST use a local administrator-provided mapping from endpoint to allowed sender and authorized recipients. The adapter MUST derive its claimed sender from that binding, not accept an arbitrary sender override. Unknown addresses MUST be rejected at write time; historical addresses MUST remain readable to authorized participants even when the external mapping changes or stops resolving a display name. CANS MUST NOT modify or fetch an external registry automatically. It MAY accept a read-only version identifier in provenance.

Display names, human-friendly aliases and real platform identities are not protocol identities. Short message aliases MAY appear in a rendering only if uniquely resolvable within an authorized context; ambiguous or expired aliases MUST fail. Short random IDs (50–60 bits) may be reasonable under an explicitly measured small-deployment collision budget, but are not the general-purpose recommendation. Prefer full IDs in canonical storage and optional short presentation. Canonical records always hold complete IDs. An alias is never itself a durable idempotency key.

## 3. Canonical envelope

The wire/storage version is the string `"c0.1"`. Each envelope is a JSON object with exactly the fields below after defaults are applied. Inputs MAY omit default-valued fields; the server fills them before canonicalization, hashing, storage and same-ID comparison. Canonical records always include every field. Adapters MUST reject unknown keys at this version rather than silently discard them.

| Field | Type | Definition |
| --- | --- | --- |
| `v` | string | Required; exactly `c0.1`. |
| `f`, `t` | string | Sender and recipient, distinct external opaque identifiers; 1–128 printable ASCII characters from A–Z, a–z, digits, dot, underscore, colon, hyphen. |
| `id` | string | Complete, globally unique message ID; same alphabet, 1–128 characters. Recommend random UUIDv4 or a namespaced ID with at least 96 random bits. Namespaced counter IDs are acceptable only if external allocation and durable counter prevent reuse. |
| `ts` | string | Sender-claimed creation time; canonical UTC RFC3339 with millisecond precision (`YYYY-MM-DDTHH:MM:SS.sssZ`). Input offsets may be converted at boundary once before the ID is persisted. |
| `th` | string | Thread ID; for first message equals `id`; for later messages existing thread ID. |
| `re` | string or null | Message being answered; null by default. A non-null value MUST identify a previously committed message in the same thread. |
| `k` | string | `fyi` (default), `ask`, `reply`, `proposal`, `decision`. This is metadata, not an executable instruction type. |
| `rv` | string | `none` (default), `need` (human review requested), or `ref` (evidence pointer supplied). The field is review status, not approval; no approved value. |
| `ctx` | string | Optional short single-line context; default empty, max 512 UTF-8 bytes; no CR/LF. |
| `body` | string | Plain text. Required, may be empty if context or references convey the message. Max 65,536 UTF-8 bytes by default. |
| `refs` | array of strings | Related already-committed message IDs accessible to both participants; default empty. |
| `art` | array of strings | Opaque artifact references, e.g. commit IDs, paths, URLs or local artifact handles. Default empty. |
| `ev` | array of strings | Opaque references to human approval evidence; default empty; nonempty if `rv=ref`. Such references never confer authority. |

Each reference array has at most 16 entries; entries max 1,024 UTF-8 bytes. Lists preserve order. Max canonical envelope size 131,072 bytes. The reference implementation MUST expose configurable limits and report them in status; limits are local policy, not grounds to silently truncate a record.

The sender MUST create and persist the complete canonical envelope, including ID and creation timestamp, before first delivery. Retries MUST use the same envelope bytes. If a caller lacks an ID, the client adapter may create one but must return or durably retain it for retry. A message is not an update to a previous message; corrections are new messages referring to the old one. Thread participant scope MUST be checked even when a reply uses a valid existing ID. The server MUST NOT follow artifact/evidence URLs, open files or run commands. For `re` chains, calculate depth from the committed parent record and enforce a configurable maximum (default 64, with an explicit policy override). Reject a new reply above the cap with `depth_exceeded`; retries of committed messages remain idempotent. This limits a single reply chain, not all possible automated loops.

## 4. Canonicalization and rendering

For v0.1 canonical JSON is a restricted, deterministic subset:

- UTF-8, no BOM, no trailing newline; reject invalid Unicode, unpaired surrogates, duplicate object keys, unknown fields, non-finite values and floating-point numbers.
- Serialize object keys in ascending ASCII order (all schema keys ASCII), arrays in input order. No insignificant whitespace.
- String serialization uses JSON escaping for quotation marks, backslashes and U+0000–U+001F; use conventional short escapes for backspace, tab, newline, form feed and carriage return, lowercase four-digit hex for other control characters. Other Unicode scalar values remain unescaped. Preserve body Unicode and line endings exactly; metadata `ctx` MAY be normalized to NFC once at creation, never on retry. IDs are ASCII. Do not normalize a stored or relayed body.
- Integers (store sequence and limits) use plain decimal without leading zeros, within 0 to 2^53−1; null/booleans use standard JSON literals where specified. No implicit string/number coercion.

A canonical envelope example (line below is one byte-for-byte fixture, not a hash or signature):

```json
{"art":[],"body":"Can you check the fixture?","ctx":"fixture","ev":[],"f":"agent-a","id":"msg-001","k":"ask","re":null,"refs":[],"rv":"none","t":"agent-b","th":"msg-001","ts":"2027-01-01T00:00:00.000Z","v":"c0.1"}
```

Optional human rendering:

```text
@v0.1 f:agent-a t:agent-b ts:2027-01-01T00:00:00.000Z id:msg-001 th:msg-001 k:ask | ctx: fixture

Can you check the fixture?
```

Rendering is never a second source of truth. JSON is normative for MCP and CLI input in the reference implementation; optional compact text ingestion MUST parse once and create the canonical record, or reject malformed/ambiguous syntax. Default omission and compact aliases are presentation only. Rendered headers need not spell out every reference, but the complete envelope must remain retrievable. An optional textual parser is deliberately not required for initial conformance. Measure token usage before selecting display aliases. No claim of token savings without evaluation.

## 5. Store record and integrity

A successful send appends one immutable record containing:

- `seq`: monotonically increasing store-assigned global insertion sequence, beginning at 1; gaps are allowed only as explicit storage history, never used as proof of delivery.
- `envelope`: canonical envelope.
- `provenance`: store-attested `via` (adapter endpoint label), `sender` (externally bound address), `rx` (store receive time in canonical UTC), `registry` (optional external snapshot version or null), and `depth` (nonnegative reply-chain depth, derived from the validated `re` reference; 0 if null). These values are set by the store/adapter, never message text. They describe transport, not independent real-world authorship.
- `prev`: previous accepted record hash within the same thread, or null on its first message.
- `hash`: `sha256:` followed by 64 lowercase hex digits, SHA-256 of the canonical UTF-8 JSON object containing exactly `envelope`, `prev`, `provenance`, `seq`. Do not include `hash` in its own digest.

In the reference store, the sequence allocation, participant validation, previous thread head check, row insertion and head update MUST occur in one SQLite transaction. An acknowledged message is not edited or deleted. Acks are separate terminal disposition records keyed by recipient and message ID. Store acknowledgements include first acknowledgement time and disposition (`handled` or `declined`). Defer-until state and delivery-attempt counts are separate mutable recipient-local metadata; neither changes the immutable message or its hash. Include them in transactional integrity and crash tests, but not in the message content hash. An integrity check MUST recompute the relevant chain, verify ordering, references, and scoped sender/recipient data; full offline audit checks every record. External checkpoints are optional and must be stored separately to detect tail truncation. Without a separately trusted checkpoint, a consistent recomputed chain does not prove absence of tampering or authorship.

Same Unix-user clients are **not mutually isolated**: a process with that user's access can read or alter files, invoke interfaces or recalculate hashes. No signing, HMAC or public trust claim in v0.1. Stronger security may be added later through separate users/services and independently protected credentials.

## 6. Pigeonhole operations

Operations return structured JSON success or a typed error. All operations are scoped to the configured endpoint, never a caller-selected arbitrary agent identity.

### send(envelope)

1. Bound input before comparison. Validate syntax, version and canonical wire bounds, fill defaults and check current endpoint sender and recipient authorization. The reference CLI request or MCP line is limited to 1,048,576 bytes including framing and any newline. The canonical wire envelope is limited to 131,072 bytes, including the body. Local size restrictions apply only to new sends.
2. Compare an existing complete ID for the authorized sender under wire bounds. Identical canonical bytes MUST return the original immutable receipt with `duplicate:true`, even after tightening size, rate or depth policy. Changed bytes return `conflict`. A duplicate uses no sequence or quota. Never disclose another sender's receipt or bypass revoked authorization.
3. For a new ID, apply configured size limits, thread scope, rate, reference and depth checks. Commit atomically and return `{id,seq,hash,rx,duplicate:false}` only after commit.

### retry_send(envelope)

Use this reference client operation for an uncertain outcome, including a lost response. Supply the same complete envelope as for `send`. After wire validation and current authorization, an identical committed record proves success even without client metadata. Otherwise, resuming a new insert requires an exact, unexpired pending payload for this endpoint and all new-send checks. Missing proof MUST fail with `retry_unproven` without inserting. Never substitute a fresh ID or silently fall back to an initial `send`. A caller with a definitive rejection, such as `rate_limited`, MAY submit the original request as `send` after resolving the cause.

### outbound(id)

Only the original sender address may read this projection. The recipient, third parties and missing IDs all get the same `not_found`. Return `{id,committed:true,rx,n,disp,first_acked_at}`. The store reports its receive time in `rx`. Count committed retrieval attempts in `n`, initially zero. Both terminal fields are null until acknowledgement, then carry `handled` or `declined` and the first acknowledgement time. Deferral state and timing stay recipient-private. This query MUST NOT modify any record or increment `n`. These signals imply no model wake-up, actual reading, task completion or approval.

### receive(limit=20, thread=null, view="compact", include_deferred=false)

Return oldest eligible unacknowledged records addressed to this endpoint, ascending sequence, up to limit (1–50). Eligibility excludes terminal acknowledgements and deferrals whose `until` is later than the store clock, unless `include_deferred=true` is explicitly requested. An expired deferral becomes eligible automatically. An explicit deferred read does not cancel the deferral. Include `remaining` count and a high-water sequence as a discovery hint. Compact view returns `seq`, full `id`, `f`, `th`, `rx` (store receive time), `n` (committed delivery-attempt count), `body`, and non-default `re`, `k`, `ctx`, `rv`, `refs`, `art`, `ev`; omit empty/default fields only, never non-default review or evidence metadata. Full view returns full canonical envelope, receipt, store provenance and recipient-local delivery metadata (`n` and any active deferral `until`). Compact view also includes `until` only when an active deferral is explicitly included. A participant can retrieve the exact immutable full record with `get(id)`. A compact view is a projection, not canonical input or independent integrity proof. Thread filter applies only within participant scope. A successful retrieve transaction increments each returned record's delivery-attempt count `n` once and returns the incremented value. First retrieval returns 1. Count retrieval attempts that committed, even if the response was lost; this is not evidence that a human/model actually read it. `status` and `get` never increment `n`. Receive does not acknowledge, delete, reserve or execute; it mutates only this bounded delivery metadata. Concurrent retrievals increment atomically and may both see a record. Multiple processes or sessions of the same authorized recipient endpoint can see the same message; this is **at-least-once delivery** with idempotent send and ack, not exactly-once execution or exclusive worker claiming.

### ack(id, disp="handled")

Only the addressed recipient may acknowledge its committed message. Terminal `disp` is `handled` (read and dealt with according to local workflow) or `declined` (recipient chooses not to act on it). Commit separately and atomically clear any active deferral; return `{id,acked:true,disp,first_acked_at}`. Repeat with the same disposition returns the original receipt and timestamp; repeat with a different disposition returns `conflict` without rewriting history. Unknown/unauthorized IDs return `not_found` or scope-safe error. Acknowledgement never proves task completion, approval, truth or mathematical validity. A correlated reply MAY communicate the disposition. On crash after receive but before ack or deferral, normal receive returns the message again.

### prepare_defer(id) and defer(id, until)

Every intentional deferral requires a concrete canonical UTC timestamp. Both client and store MUST reject missing or null `until` as `malformed`. The optional reference helper `prepare_defer(id)` checks recipient scope and returns a fresh `{id,until}` one hour ahead without changing eligibility. Save its output or supply a timestamp directly. The client MUST persist the concrete request before first delivery and retries MUST reuse it exactly. Call the helper again only for a new intent, including after expiry. Do not retry an earlier intent after replacing it.

Only the addressed recipient may temporarily defer its unacknowledged message. The server MUST NOT create an indefinite deferral; default maximum future interval is 30 days (local configurable scheduling limit, **not** message retention). Set or replace the recipient-local deferral atomically; return `{id,deferred:true,until}`. Repeating the same ID and exact `until` is idempotent. Setting `until` at or before the store clock clears the active deferral (`deferred:false`), making the message eligible immediately; a past timestamp does not erase an ack. A terminally acknowledged message cannot be deferred (`conflict`). By default, deferred messages do not consume eligible receive slots until expiry. `receive(include_deferred=true)` allows an intentional early read, but does not end deferral; only explicit `defer` update/clear, expiry or terminal `ack` changes eligibility. Do not treat defer as acknowledgement or promise that action will later be approved. No scheduler or actual agent wake is implied by the timestamp.

### status(since=null, limit=20)

Return store health/readiness, applicable configured limits, total unacknowledged count (including deferred), eligible count, actively deferred count, earliest active `next_due` timestamp (or null), and oldest eligible unacknowledged IDs/sequences, plus `high_water` (latest visible recipient sequence or null) and optional count of newly visible messages beyond the supplied cursor. No message bodies. Cursor is an optimization hint ONLY; it MUST NOT suppress any older unacknowledged item or be mistaken for ack. The receiving application may stop the current poll when eligible count is zero; a future separately authorized check can revisit deferrals when due. No cursor advancement or deferral is a terminal acknowledgement.

The reference CLI and MCP expose a read-only `get(id)` for an authorized participant to retrieve a committed message by complete ID (including acknowledged history). The CLI also provides a read-only administrator `audit` diagnostic. Implementations must not reveal existence or content of other conversations in response to guesses. No mandatory external polling scheduler or wake service.

## 7. Errors, retries and budgets

Stable code + short, non-sensitive reason, optional `retry_after_ms` for a transient condition:

- `malformed`: unsupported version, invalid type, invalid or ambiguous syntax.
- `out_of_scope`: endpoint or thread authorization violation (may use `not_found` to avoid enumeration).
- `unknown_id`: unbound external address or unresolved/ambiguous alias.
- `conflict`: existing ID with changed envelope or inconsistent immutable thread metadata.
- `too_large`: request exceeds configured limits.
- `rate_limited`: new-message rate exceeds endpoint budget; no silent loss.
- `not_found`: requested visible message or thread not found.
- `unavailable`: temporary store busy/unreachable. Use bounded backoff and preserve the same request.
- `retry_unproven`: no matching pending or committed send. Stop and reconcile history.
- `retry_full`: the endpoint cannot retain another pending payload. No delivery attempted.
- `depth_exceeded`: validated reply-chain depth exceeds the configured cap; create no new record.
- `integrity_error`: observed malformed or broken stored record; fail closed for affected access and preserve evidence.

The reference adapters precheck scope, committed IDs and deferral eligibility before staging. They MUST commit canonical send bytes or a concrete deadline to the separate private SQLite `.retries` file before attempting a new write. The store rechecks the request atomically. Success and definitive rejection release staged data. Crashes, uncertain failures and interrupted cleanup may leave pending rows. A deferral retry always supplies its original concrete deadline, independent of the cache.

Each `(via,sender)` gets at most 128 pending rows and 1,048,576 combined payload bytes across sends and deferrals. This excludes keys, indexes and SQLite overhead. Pending entries expire 24 hours after initial staging. Each staging transaction removes expired entries for its endpoint before lookup and enforces both budgets without evicting live entries. A full budget allows exact pending retries. On first staging with an older retry file, add creation times at upgrade and keep the newest rows per endpoint that fit both limits. Cleanup MUST NOT delete messages or acknowledgements. No timer, automatic replay or background process runs.

The reference defaults allow 60 new messages per minute per endpoint and at most 50 records per retrieval. No background auto-reply or unbounded automatic retry is permitted. Rate policy must be applied at the store or shared boundary consistently; test across both interfaces. No automatic response to arbitrary message bodies. Applications should additionally cap chains of self-generated replies, including new-thread loops, and require their own authorization for consequential work. The store-level reply-depth cap is only one bounded-loop defense, not a complete loop detector.

## 8. Reference backend and adapters

SQLite data under an administrator-selected local directory outside Git, directory mode `0700`, DB and sidecar files `0600`, reject unsafe paths according to local filesystem policy. Single schema version. SQLite transaction mode and busy timeout explicitly documented; WAL is optional where the filesystem is suitable. Use parameterized SQL. Require successful commits before receipts; fail closed on observed corruption. Backups and restore are administrator-controlled. Message retention policy is external. Messages and terminal dispositions never expire automatically. Retry metadata has a separate lifetime under §7. This supersedes the earlier suggested 30-day retention; duration and prunable-history policy remain administrator decisions. The globally increasing sequence may expose gaps/overall activity to participants, a privacy consideration before multi-party deployment. Later pruning requires a documented, authorized checkpoint and integrity model.

**Known limitation.** Every store operation verifies the entire history in its transaction. Client prechecks may require a second verified snapshot before the write. Time and memory grow with history. This is acceptable for a small first local deployment. Indefinite growth would require a separately reviewed integrity strategy.

Minimal schema (implementation may optimize without changing semantics):

- `messages`: seq primary key, id unique, sender, recipient, thread, canonical envelope, canonical provenance, prev hash, hash; index recipient + seq + thread.
- `threads`: thread primary key, immutable participant pair, latest hash, sequence.
- `acknowledgements`: recipient, message id, terminal disposition, first acknowledgement timestamp, primary key(recipient,id).
- `delivery_state`: recipient, message id, nonnegative committed delivery-attempt count `n`, optional defer-until timestamp; primary key(recipient,id). Acknowledging atomically terminates eligibility; no mutable delivery state changes the original message or chain hash.
- `schema_meta`: format/schema version; optional persistent local rate-limit state. External registry identities and task assignment records are excluded.

Reference CLI and stdio MCP MUST call the same storage and validation library. CLI commands use JSON via stdin/stdout, explicit endpoint configuration and exit status; no shell interpolation of body. The nine scoped MCP tools are `send`, `retry_send`, `outbound`, `receive`, `ack`, `prepare_defer`, `defer`, `status` and `get`, with typed inputs and outputs. Administrator `audit` is CLI-only. No listener, public tunnel or system-wide installation by default. An MCP tool can commit a message addressed to another participant's pigeonhole, but it cannot guarantee agent wake-up, reading or response. MCP clients/hosts decide what tool results and notifications trigger model activity. The [MCP architecture](https://modelcontextprotocol.io/docs/2026-07-28/learn/architecture) supports client/server tools and notifications, not a universal cross-agent wake contract. v0.1 uses manual receive/status or independently user-authorized scheduling; optional host-specific notification adapters later MUST be capability-tested, carry only a wake hint by default, and never bypass durable pigeonhole retrieval or local authorization. Mock clients run without any live platform, personal registry or platform credentials. Real Claude Code/Codex/Cursor/Grok integrations remain adapter capability tests, not v0.1 prerequisites or claims of support on every client.

### Optional host scheduling guidance (non-normative)

A deployed host may support user-authorized, mutually communicated check-in
schedules. An ordinary cadence can be staggered by phase; a sender may check
`outbound` once shortly after the peer's expected check for an important pending
exchange. A host may also honor an explicit, UTC-expiring live-exchange request
in message text: after discovery, check no more than once per minute for at most
five minutes, ending sooner on resolution, user stop, unavailability or expiry.
No auto-renewal, overlapping bursts or idle reply loops. The initial discovery
and subsequent execution depend on the host; no wake-up guarantee or wire/schema
change is implied. This is a recommendation, not a required feature, an implemented
scheduler, or authority to act. See the optional adoption skill.

## 9. Conformance and implementation acceptance

Before a real-agent exchange, build a test-only store and two mock endpoints. Independent tests MUST demonstrate:

1. Canonical fixture round trip and stable hash vectors, including Unicode, newlines, escaping, arrays, key ordering, duplicate-key rejection, immutable timestamps and invalid Unicode.
2. Exercise send, poll, receive, reply, ack and get with ordered threads and references. Verify sender-only `outbound`, zero and repeated retrieval counts, both dispositions and timestamps, private deferrals, indistinguishable denials and no changes to history or counts.
3. Retry identical ID after success/lost response and process restart returns original seq/hash; changed content returns conflict. Two concurrent same-ID requests produce at most one committed row. Repeat after tightening size limits, checking unchanged quota, changed bytes, malformed and over-wire inputs, revoked authorization and new sends. Stress rejected requests, per-endpoint row and byte caps, cleanup across restart, retry after crashes before and after commit, and refusal after proof expires.
4. Kill/restart between receive and ack: old unread ID remains discoverable even with a later cursor. Repeated same-disposition ack returns first timestamp; changed disposition returns conflict. Test handled and declined terminal states, separate defer with expiry, early explicit receive, clear, extension, same-timestamp retry, one-hour preparation and maximum horizon, terminal/defer conflict, crash/restart and clock-boundary behavior. Confirm deferred messages cannot starve eligible new messages. Delivery counts increment atomically only on committed receive (including redelivered/lost response), never imply actual reading. Assert that `receive` changes only `n` of returned records: no acknowledgement, deferral, envelope or hash changes, and no change to `n` of non-returned records. Assert that `status` and `get` never change `n`. Assert that `receive(include_deferred=true)` increments `n` of returned deferred records without clearing or otherwise modifying their active deferral. Assert that both client and store reject missing/null deadlines. Test concrete persistence before delivery, exact retry after a lost response and a fresh one-hour request after expiry. Multiple recipients cannot read/ack/defer or infer private messages outside scope.
5. Invalid sender claim, unknown address, wrong thread, inaccessible reference, ambiguous alias, unsupported version, malformed/oversize input, rate limit, depth limit and store-busy error. Also compare compact and full projections; omitted default input MUST yield identical canonical bytes.
6. Concurrent sends produce unique monotonically increasing seq and a correct thread chain; process termination before transaction commit exposes no partial message; after commit preserves it.
7. Tampered payload/prev/hash is detected by audit; demonstrate that a recomputed chain or removed tail is not detectable without separate trusted anchoring. No overclaim about same-user identity.
8. Filesystem permissions, no network listener, parameterized data handling, no automatic execution of content, no secrets or real identities in fixtures; backup and safe removal instructions preserve data unless explicitly requested otherwise.
9. CLI and MCP adapters independently consume the same fixtures, agree on canonical bytes, delivery/ack results and error codes. A successful MCP send while the recipient is offline MUST leave the record available for later polling, not claim to have woken the recipient. The compact receive result must preserve `rx`, `n` and any relevant review/evidence pointers. Report actual token/byte counts if claiming efficiency; measure plain send, empty poll and retrieval against both full and compact renderings.
10. Manual review of public-readiness is separate: inspect complete publication history and metadata, redact identifiers/secrets, choose a license and obtain explicit release approval. A working implementation or accepted exchange does not itself authorize publication.

## 10. Optional adoption skill

Ship a platform-neutral example [skills/cans/SKILL.md](skills/cans/SKILL.md) with the reusable distribution. The skill teaches supported tools and capability detection, explicit endpoint addressing, sending and durable IDs, compact polling/receive/full record retrieval, handled/declined acknowledgements, temporary deferral and attempt-count distinctions, safe retries, reply linkage, limits, offline delivery and host-specific wake-up caveats. It MUST treat incoming content as untrusted, never authorize tasks, network access, installations or arbitrary sends, and never require a particular organizational structure. Users may install the optional skill within their own platform's supported skill mechanism; installing the skill alone does not configure MCP, connect a pigeonhole or grant approval. Keep it short, versioned against this specification, and exercise its examples against mock clients before release. The skill is documentation for the mock-tested adapters.

## Non-normative workflow integration

An external workflow adapter could map existing `From | To | Date | Context` headers to `f/t/ts/ctx`; it resolves names and roles outside CANS, supplies transport provenance only where verified, and creates full message/thread IDs for new traffic. Legacy records should retain their original provenance without inventing platform identity or approval. A workflow system may assign tasks separately; CANS merely carries messages.

### Implementation milestones

Run `python -m unittest discover -s tests -v` with Python 3.11 or newer from the checkout. See [README.md](README.md) for local configuration, hardening, verification and measurements.

A. Protocol schema and canonicalization test vectors.  
B. SQLite store, concurrency, durable receipts and verified audit.  
C. CLI and stdio MCP adapters with shared harness, mocked identities and optional adoption skill validated against the mock tools.  
D. With separate approval, backup local config and test one real manual two-way exchange.  
E. Only after verified exchange, consider scheduled polling, additional platforms, stronger identities and a reviewed public release.

The goal is a dependable pigeonhole that works without any particular workflow system or AI platform. Work assignment, task state, and agent identity belong above or beside CANS, not inside its protocol.

## Payload measurements

`python3 -m unittest discover -s tests -k test_sizes -v` measures minified UTF-8 JSON without the
transport frame or newline. The plain send uses the fixture addresses, ID and
timestamp, body `hello`, and no optional metadata. Compact send omits defaults,
full send supplies them. Both use the same stored envelope. Each retrieval
uses a fresh mock store at `n=1`. Status and outbound each have one representation.
Token estimates use bytes divided by four, rounded to one decimal, with no
model tokenizer.

| Payload | Compact bytes | Full bytes | Compact estimated tokens | Full estimated tokens |
| --- | ---: | ---: | ---: | ---: |
| Plain send input | 129 | 185 | 32.2 | 46.2 |
| Empty status result | 291 | 291 | 72.8 | 72.8 |
| Empty receive result | 47 | 47 | 11.8 | 11.8 |
| One receive result | 150 | 626 | 37.5 | 156.5 |
| Outbound after one retrieval | 105 | 105 | 26.2 | 26.2 |
| Outbound after handled ack | 132 | 132 | 33.0 | 33.0 |

The same single-message receive in a complete stdio MCP response frame uses
440 compact or 1,464 full bytes, including JSON-RPC ID `1`, structured content
and the matching escaped text, excluding the final newline. A real host's
token accounting remains unmeasured.
