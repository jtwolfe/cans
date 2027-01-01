"""JSON Schemas for the MCP tools. Byte limits are enforced on UTF-8 at runtime."""
from dataclasses import asdict
from typing import Any

from . import WIRE_VERSION
from .protocol import ID_PATTERN, KINDS, MAX_INTEGER, REVIEWS, UTC_PATTERN, Limits

Schema = dict[str, Any]


def obj(properties: Schema, optional: tuple[str, ...] = ()) -> Schema:
    return dict(type="object", properties=properties, additionalProperties=False,
                required=[key for key in properties if key not in optional])


def array(items: Schema) -> Schema:
    return dict(type="array", items=items)


def nullable(value: Schema) -> Schema:
    return {"anyOf": [value, {"type": "null"}]}


def choice(*values: str) -> Schema:
    return dict(type="string", enum=list(values))


TEXT = dict(type="string")
BOOL = dict(type="boolean")
ID = dict(type="string", pattern=f"^{ID_PATTERN}$")
TIME = dict(type="string", pattern=f"^{UTC_PATTERN}$")
HASH = dict(type="string", pattern="^sha256:[0-9a-f]{64}$")
NUMBER = dict(type="integer", minimum=0, maximum=MAX_INTEGER)
SEQ = dict(NUMBER, minimum=1)
LIMIT = dict(type="integer", minimum=1, maximum=50, default=20)
DISP = choice("handled", "declined")
OPTIONAL = dict(re=nullable(ID), k=choice(*KINDS), ctx=TEXT, rv=choice(*REVIEWS),
                refs=dict(array(ID), maxItems=16), art=dict(array(TEXT), maxItems=16),
                ev=dict(array(TEXT), maxItems=16))
ENVELOPE = dict(v=choice(WIRE_VERSION), f=ID, t=ID, id=ID, ts=TIME, th=ID, body=TEXT, **OPTIONAL)
RECEIPT = obj(dict(id=ID, seq=SEQ, hash=HASH, rx=TIME, duplicate=BOOL))
PROVENANCE = obj(dict(via=ID, sender=ID, rx=TIME, registry=nullable(TEXT), depth=NUMBER))
RECORD = dict(seq=SEQ, envelope=obj(ENVELOPE), provenance=PROVENANCE, prev=nullable(HASH), hash=HASH)
FULL = obj(dict(**RECORD, receipt=RECEIPT, n=SEQ, until=TIME), ("until",))
COMPACT = obj(dict(seq=SEQ, id=ID, f=ID, th=ID, rx=TIME, n=SEQ, body=TEXT, until=TIME,
                   **OPTIONAL), (*OPTIONAL, "until"))
STATUS = obj(dict(ready=BOOL, limits=obj(dict.fromkeys(asdict(Limits()), NUMBER)),
                  oldest=array(obj(dict(id=ID, seq=SEQ))), unacknowledged=NUMBER, eligible=NUMBER,
                  deferred=NUMBER, next_due=nullable(TIME), high_water=nullable(SEQ), new=NUMBER),
             ("new",))


def tool(name: str, description: str, inputs: Schema, outputs: Schema) -> Schema:
    return dict(name=name, description=description, inputSchema=inputs, outputSchema=outputs)


TOOLS = [
    tool("send", "Put a message in the addressed pigeonhole. Use retry_send after a lost response.",
         obj(ENVELOPE, ("f", *OPTIONAL)), RECEIPT),
    tool("retry_send", "Retry an uncertain send with the identical envelope. Requires proof.",
         obj(ENVELOPE, ("f", *OPTIONAL)), RECEIPT),
    tool("receive", "Retrieve eligible messages from your pigeonhole. Each returned attempt increments n.",
         obj(dict(limit=LIMIT, thread=nullable(ID), view=choice("compact", "full"),
                  include_deferred=BOOL), ("limit", "thread", "view", "include_deferred")),
         obj(dict(messages=array({"oneOf": [COMPACT, FULL]}), remaining=NUMBER,
                  high_water=nullable(SEQ)))),
    tool("ack", "Record terminal disposition, default handled.",
         obj(dict(id=ID, disp=DISP), ("disp",)),
         obj(dict(id=ID, acked=BOOL, disp=DISP, first_acked_at=TIME))),
    tool("prepare_defer", "Make a new one-hour request. Save the result and pass it to defer.",
         obj(dict(id=ID)), obj(dict(id=ID, until=TIME))),
    tool("defer", "Set a UTC deadline or clear with a past time. Retry with the same until.",
         obj(dict(id=ID, until=TIME)),
         obj(dict(id=ID, deferred=BOOL, until=TIME))),
    tool("status", "Check readiness, limits, counts and oldest eligible IDs without bodies.",
         obj(dict(since=nullable(NUMBER), limit=LIMIT), ("since", "limit")), STATUS),
    tool("outbound", "Sender only. Check commit, retrieval attempts and disposition. "
         "No proof of wake-up, reading, completion or approval.",
         obj(dict(id=ID)), obj(dict(id=ID, committed=dict(type="boolean", const=True),
                                   rx=TIME, n=NUMBER, disp=nullable(DISP),
                                   first_acked_at=nullable(TIME)))),
    tool("get", "Read immutable history by full ID as a participant.", obj(dict(id=ID)), obj(RECORD)),
]
