import pytest

from treg.application import call_history


@pytest.mark.parametrize(("note", "reason"), [
    ("expired: this answer is no longer on file", "expired"),
    ("expired: the served child's answer is no longer on file", "expired"),
    ("hash-only: the provider's licence or the size cap did not allow keeping the bytes", "hash_only"),
    (call_history._WITHHELD["opted_out"], "withheld"),
    (call_history._WITHHELD["unchecked"], "withheld"),
    ("not stored yet: the async task is still pending", "pending"),
    ("not stored yet: the async task is still pending. Call task_status(call_id='ref') to check it.", "pending"),
    (call_history._pending_note("ref"), "pending"),
    (call_history._MAY_STILL_COME, "pending"),
    (call_history._UNREACHABLE, "unreachable"),
    ("not stored: the routed call was a miss and returned no linked provider answer", "routed_miss"),
    ("No provider answer was linked to this routed call. Read an individual child with GET /calls/<child call_ref>/result.",
     "not_linked"),
    ("No provider answer was linked to this routed call and no child calls are on file.", "not_linked"),
    (call_history._UNAVAILABLE, "unverified"),
    ("The served child's answer cannot be read as UTF-8 text.", "unverified"),
    ("not stored: the routed call failed", "not_stored"),
    ("not stored: the async task failed, so there is no terminal answer on file", "not_stored"),
    ("not stored: the async task timed out before producing a terminal answer", "not_stored"),
    ("not stored: the async task settled and no terminal answer is on file", "not_stored"),
    ("not stored: no recording of the served child's answer is on file", "not_stored"),
    ("not stored: calls on your own tools are relayed without being kept, and an own-key answer is kept only "
     "when it fit the archive's size cap while recording was on", "not_stored"),
    ("not stored: the call failed, so there is no answer on file", "not_stored"),
    ("not stored: recording was off when this call was made", "not_stored"),
    ("unknown private detail", "other"),
    (None, "other"),
])
def test_unavailable_reason(note, reason):
    assert call_history.unavailable_reason({"stored": False, "note": note}) == reason
    assert call_history.unavailable_reason({"stored": True, "note": note}) is None
