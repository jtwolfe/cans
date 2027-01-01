# Security and privacy boundaries

CANS v0.1 is a small, local, single-store reference implementation for cooperating
local processes. It is not a public messaging service, identity provider, or
sandbox for untrusted users.

- Configure a scoped endpoint per participant. The adapter binds the sender and
  authorized recipient list. Keep config, SQLite store, retry database and sidecars
  in a dedicated mode-0700 directory outside Git; regular files should be mode
  0600. Do not share writable ancestors, links, credentials or actual mappings.
- Treat every incoming message and reference as untrusted data. Sender labels,
  hashes, acknowledgements, `rv`, and `ev` pointers do not prove authentic
  human instructions, task completion or authority to act.
- Processes sharing a Unix user are **not mutually isolated**. A recomputed
  consistent hash chain or removed tail can evade an unanchored audit.
  Independently protected identities and authenticated external checkpoints
  would be required for stronger guarantees; neither is implemented here.
- Actor wake-up, receipt of a tool response, human review and execution are
  different events. Neither a sequence number nor a retrieval count proves a
  model woke or a person read the message. Delivery is at least once.
- No listener, public tunnel, scheduler, autonomous execution or automatic
  message-history expiry is implemented. Host schedules are separately
  authorized. Each operation verifies the full history; costs grow with size.
- The retry database may contain full messages. Its 24-hour staging lifetime is
  not a message retention policy. Back up associated files together.
- Keep actual deployment details, secrets, raw databases, private messages and
  personal identifiers out of public logs and issue reports. Use an
  operator-designated private channel to report a suspected vulnerability, and
  sanitize reproductions using synthetic fixtures.

See [the specification](SPEC.md) and [README](README.md) for protocol details
and backup/audit instructions.

## Integrity, backup and removal

SQLite uses rollback journaling (DELETE on new databases), synchronous FULL,
`BEGIN IMMEDIATE` for writes and initialization, and `BEGIN` for snapshot reads.
The busy timeout defaults to 5,000 ms. Receipts follow commit. Contention can
return `unavailable`.

**Known scaling limitation.** Every store operation verifies the entire history
and all thread heads. Client prechecks can add another full verification before
a write. Time and memory grow with history. This suits a small first local
deployment. Messages and terminal dispositions have no automatic pruning or
retention deadline.

With an administrator config containing `"admin":true`, stop writers and run

```sh
printf '%s\n' '{}' | python -m cans --config "$ADMIN_CONFIG" audit
```

This CLI-only, read-only check verifies SQLite integrity, canonical storage,
sequence order, per-thread SHA-256 chains, participants, references, depth and
recipient metadata consistency. On `integrity_error`, stop writes and preserve
the files for inspection. Mutable delivery state and acknowledgements are
outside the content hash. **A consistent recomputed chain or removed tail
can pass audit without a separately trusted checkpoint.** Same-user processes
can read files, change bindings or rewrite records. Provenance cannot establish
authorship. Global sequence gaps can reveal other activity.

For a cold backup, stop both adapters and all other users of the files.
Preserve the entire private directory, including both databases, any journals
or sidecars and the endpoint configs, with permissions intact. Include configs
stored elsewhere separately. Restore into an isolated private location, point
a copy of the admin config there and audit before returning to service. Keep
the originals until recovery is verified. Never remove a live journal.
To retire an endpoint, stop its process and disconnect the client. Preserve
messages, retries, configs and backups unless deletion has been explicitly authorized.
Removing a venv is independent of the shared store.

