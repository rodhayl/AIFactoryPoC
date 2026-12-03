# Same-dispatch native result correction

This is a narrow recovery operation for an otherwise correlated native JSON
receipt whose summary or criterion evidence exceeds the existing limits. It is
not a retry of the task, a new job, a new conversation, a reservation release,
or acceptance of the result.

## Producer and validator

The normal producer prompt now states the unchanged limits: summary 1–8000
characters, each criterion evidence 1–16000 characters, UTF-8 JSON at most
200000 bytes. Long evidence stays in retained artifacts and is referenced from
the receipt. The bridge does not truncate or normalize an invalid receipt.

`local_result` first checks its fixed no-follow path, regular single-link file,
size and timestamp, exact schema, native job ID and nonce, criterion IDs/types,
and completed/failed status. Only otherwise valid length violations expose a
`result_correction` diagnostic with schema
`aiorchestrator-result-correction/1`, `eligible: true`, `source_sha256`, and safe
issue lengths. Invalid identity/schema, links and oversized files remain
unknown and do not enable this operation. No native nonce, content or path is
included in the diagnostic.

## Capability and request

The native remote Herdr adapter derives `result_correction_supported: true`
and `result_correction_schema` from its existing dispatch/results authority,
enabled dispatch and confirmed handoff. Stored operations and binding hash
are unchanged. CONTROL and the separate in-process SameQueueAdapter do not
advertise or accept this operation. This does not implement AIO primary-job
recovery or change the reservation state of a different job.

The authenticated existing bridge envelope uses operation
`request_result_correction`, with `command_id == idempotency_key == correction_id`.
Its payload is exactly:

```json
{
  "dispatch_id": "the-original-dispatch",
  "correction_id": "one-unique-stable-correction-key",
  "expected_result_sha256": "64-lowercase-hex-characters"
}
```

There is no caller-controlled prompt, target, task, nonce or new thread. The
original journal, binding hash, job target, native thread/pane/terminal/workspace,
idle/done owner, unpaused native queue and current result hash are checked.
After a durable intent stores the original bytes, the same preflight is checked
again immediately before one deterministic, format-only prompt to the same
owner. The original task instructions are not resent. No job or reservation
is changed by requesting correction.

## Idempotency, outcome and replay

The private journal retains original bytes and a unique `(dispatch_id,
source_sha256)` correction. Duplicate requests replay the saved outcome. A
lost transport reply or crash after claim remains UNCERTAIN and is never resent,
including under a new key. Only a proved pre-send refusal is BLOCKED. The native
protocol can explicitly retry that same identical BLOCKED request after its
preflight is repaired, but never while another correction for that dispatch may
have been delivered. The central GUI/Git implementation keeps retries read-only;
it does not automatically rearm BLOCKED requests or invent a replacement key.

The ACK has `dispatch_id`, `correction_id`, `source_sha256`, `correction_state`
(DELIVERED, UNCERTAIN or BLOCKED), `technical_status: unknown` and
`acceptance: NOT_INFERRED`. Original status/results also project this ACK as
`result_correction_request`. A correction ACK cannot finish an execution.

Normal observation validates the corrected bytes before changing native job
state. For a potentially delivered correction, original job ID, nonce, status,
and every criterion ID/met must match the privately archived source. Changing a
failure into success remains unknown and does not terminalize the job. The
active correction, not a later blocked preflight, selects the archived source.
Only a valid owner-produced receipt goes through the normal execution closure;
user acceptance and dependent work remain separately controlled.

## Deployment and live verification

Install the reviewed code in the existing central service and the existing
native bridge owner without changing their configuration, credentials, network,
pauses, STOP controls or binding identity. Reverify the existing machine's
capability and refresh the original result. If a channel or queue is paused,
stop the request rather than silently enabling it. A code delivery alone is not
evidence that a live receipt was corrected or that a turn was released.

Tests use synthetic receipts/owners, temporary databases and in-process
transports. They do not call a live agent, model or socket. They cover strict
boundaries, identity/schema/link rejection, archive fidelity, unchanged original
job/journal, concurrent/restarted replay, lost replies, pre-send pause/hash races,
unsupported adapters, BLOCKED cross-hash fences and preserved failed outcomes.
