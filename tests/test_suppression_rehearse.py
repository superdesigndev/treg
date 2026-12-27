"""Rehearse mode: the answer cut tried on a sample, counted and nothing else. Every person is made up."""
from __future__ import annotations

import asyncio
import gzip
import json
import random
import threading
import time

import pytest
from httpx import AsyncClient

from treg import analytics, archive
from treg.application import suppression as staff_suppression
from treg.application.call import service as call_service
from treg.application.call import suppression, suppression_rehearse as rehearsal
from treg.application.call.types import UpstreamResponse
from treg.config import get_settings
from treg.domain.catalog import store as catalog_store
from treg.domain import suppression as rules
from treg.domain.suppression import answers

from test_archive import _own_key, _rows, serve  # noqa: F401
from test_marketplace_call import EP, _balance, _fake_relay, platform_on  # noqa: F401
from test_suppression_call import _own_tool

PEOPLE = {"people": [{"full_name": "Jane Example", "email": "jane@example.com"},
                     {"full_name": "Omar Example", "email": "omar@example.com"}]}
ANSWER = json.dumps(PEOPLE, indent=1).encode()
CALL = f"/call/{EP}?aweme_id=7&count=5"


@pytest.fixture
def people_tool(platform_on, monkeypatch):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "people_data", True)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, ANSWER))


@pytest.fixture
def rehearse(people_tool, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "rehearse")
    monkeypatch.setattr(get_settings(), "suppression_rehearse_percent", 100)


@pytest.fixture
def events(monkeypatch):
    """Every analytics event, as (distinct id, event, properties, groups)."""
    seen: list[tuple] = []
    monkeypatch.setattr(analytics, "capture",
                        lambda who, event, props=None, **kw: seen.append((who, event, props, kw)))
    return seen


async def _drain() -> None:
    """Wait for the rehearsals in progress."""
    await asyncio.gather(*(task for task in asyncio.all_tasks() if task.get_name() == rehearsal.TASK))


async def _rehearsed(events) -> list[dict]:
    await _drain()
    return [props for _, event, props, _ in events if event == "optout_answer_rehearsed"]


def _try(answer, *, phone_tool: bool = False, plain_lists: bool = False) -> dict:
    body = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
    return _counted(rehearsal.rehearse(body, "", frozenset(), phone_tool=phone_tool, plain_lists=plain_lists))


def _counted(found: dict) -> dict:
    """`found` without its CPU time, which every rehearsal reports, and without the prefilter state
    of a rehearsal given no list."""
    cpu_ms = found.pop("cpu_ms")
    assert isinstance(cpu_ms, int) and cpu_ms >= 0
    assert found.pop("prefilter_state", "no_list") == "no_list"
    return found


async def test_a_metered_answer_is_rehearsed_with_no_list_no_key_and_the_switch_off(
        clients: AsyncClient, rehearse, events):
    assert not get_settings().suppression_enabled and not get_settings().suppression_key
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER
    (event,) = await _rehearsed(events)
    assert event.pop("ms") >= 0 and event.pop("cpu_ms") >= 0
    assert event == {"endpoint_id": EP, "result": "would_cut", "rows": 1, "skipped_shared": {}, "skipped_phones": {},
                     "answer_bytes": len(ANSWER), "sample_percent": 100, "prefilter_state": "no_list"}


async def test_an_answer_keyed_by_profile_url_is_rehearsed_and_sent_unchanged(
        clients: AsyncClient, rehearse, events, monkeypatch):
    keyed = json.dumps({"profiles": {f"https://www.linkedin.com/in/{first}-example": {"full_name": f"{first} Example"}
                                     for first in ("jane", "omar", "lin")}}).encode()
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, keyed))
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == keyed
    (event,) = await _rehearsed(events)
    assert (event["result"], event["rows"]) == ("would_cut", 1)


async def test_the_answer_the_charge_and_the_archive_are_the_same_as_with_the_mode_off(
        clients: AsyncClient, serve, people_tool, monkeypatch, events):
    seen = []
    for n, mode in enumerate(("off", "rehearse")):
        monkeypatch.setattr(get_settings(), "suppression_answer_mode", mode)
        monkeypatch.setattr(get_settings(), "suppression_rehearse_percent", 100)
        before = await _balance(clients)
        r = await clients.get(f"/call/{EP}?aweme_id={n}")
        _, snaps = await _rows()
        headers = {k: v for k, v in r.headers.items() if k != "x-treg-call-id"}
        seen.append((r.content, headers, before - await _balance(clients), snaps[-1].content_hash, len(snaps) - n))
    assert seen[0] == seen[1]
    assert len(await _rehearsed(events)) == 1


async def test_an_archive_hit_is_rehearsed_too(clients: AsyncClient, serve, rehearse, events):
    await clients.get(CALL)
    await archive.drain()
    r = await clients.get(CALL)
    assert r.headers["X-Treg-Cache"] == "hit" and r.content == ANSWER
    assert [e["result"] for e in await _rehearsed(events)] == ["would_cut"] * 2


async def test_an_own_key_answer_held_whole_is_rehearsed(
        clients: AsyncClient, serve, rehearse, events):
    await _own_key(clients)
    live = await clients.get(CALL)
    await archive.drain()
    hit = await clients.get(CALL)
    assert hit.headers["X-Treg-Cache"] == "hit" and live.content == hit.content == ANSWER
    assert [e["result"] for e in await _rehearsed(events)] == ["would_cut"] * 2


async def test_an_own_key_answer_still_streams_and_is_counted(clients: AsyncClient, rehearse, events, monkeypatch):
    started, finish = [], asyncio.Event()

    async def relay(*a, **kw):
        async def chunks():
            started.append(1)
            yield ANSWER[:20]
            await finish.wait()
            yield ANSWER[20:]

        async def close():
            return None

        return UpstreamResponse(200, (), chunks(), close)

    monkeypatch.setattr(call_service, "relay", relay)
    await _own_key(clients)
    call = asyncio.create_task(clients.get(CALL))
    while not started:
        await asyncio.sleep(0)
    (event,) = await _rehearsed(events)
    assert event == {"endpoint_id": EP, "result": "not_whole", "over_limit": "unknown", "sample_percent": 100}
    finish.set()
    assert (await call).content == ANSWER


def _answered(body: bytes | None) -> rehearsal.Answered:
    return rehearsal.Answered(EP, "https://vendor.example/x", "GET", None, body)


def _response(*headers: tuple[bytes, bytes], status: int = 200) -> UpstreamResponse:
    return UpstreamResponse(status, headers, None, None)


@pytest.mark.parametrize("length, encoding, over", [
    (b"9000000", b"", "yes"), (b"9000", b"identity", "no"), (b"x", b"", "unknown"), (b"9000", b"gzip", "unknown")])
async def test_a_streamed_answer_says_if_it_declares_more_than_the_limit(rehearse, events, length, encoding, over):
    rehearsal.sample(_answered(None), _response((b"Content-Length", length), (b"Content-Encoding", encoding)))
    assert [e["over_limit"] for e in await _rehearsed(events)] == [over]


async def test_a_request_naming_a_listed_person_is_still_not_refused(clients: AsyncClient, rehearse, monkeypatch):
    monkeypatch.setattr(get_settings(), "suppression_key", "test-key")
    await staff_suppression.add("email", "jane@example.com", note="test", added_by="test")
    r = await clients.get(CALL + "&email=jane@example.com")
    assert r.status_code == 200 and r.content == ANSWER


async def test_only_a_2xx_answer_of_a_people_tool_is_rehearsed(clients: AsyncClient, rehearse, events, monkeypatch):
    rehearsal.sample(_answered(ANSWER), _response(status=404))
    rehearsal.sample(_answered(ANSWER), _response((b"content-type", b"image/png")))
    rehearsal.sample(None, _response())
    monkeypatch.setitem(catalog_store.load().by_id[EP], "people_data", False)
    await clients.get(CALL)
    assert await _rehearsed(events) == []


async def test_mode_off_and_a_zero_sample_start_no_task(clients: AsyncClient, people_tool, events, monkeypatch):
    def never(*a, **kw):
        raise AssertionError("started")

    monkeypatch.setattr(rehearsal, "rehearse", never)
    assert get_settings().suppression_answer_mode == "off"
    monkeypatch.setattr(get_settings(), "suppression_rehearse_percent", 100)
    assert (await clients.get(CALL)).status_code == 200
    before = asyncio.all_tasks()
    rehearsal.sample(_answered(ANSWER), _response())
    assert asyncio.all_tasks() == before
    monkeypatch.setattr(get_settings(), "suppression_answer_mode", "rehearse")
    monkeypatch.setattr(get_settings(), "suppression_rehearse_percent", 0)
    assert (await clients.get(CALL)).status_code == 200
    before = asyncio.all_tasks()
    rehearsal.sample(_answered(ANSWER), _response())
    assert asyncio.all_tasks() == before and await _rehearsed(events) == []


async def test_one_scan_runs_at_a_time_and_the_others_are_skipped_and_counted(rehearse, events, monkeypatch):
    go, threads = threading.Event(), set()

    def slow(*a, **kw):
        threads.add(threading.current_thread())
        go.wait(10)
        return {"result": "no_identifier"}

    monkeypatch.setattr(rehearsal, "rehearse", slow)
    for _ in range(3):
        rehearsal.sample(_answered(ANSWER), _response())
    go.set()
    assert sorted(e["result"] for e in await _rehearsed(events)) == ["no_identifier", "skipped", "skipped"]
    assert len(threads) == 1 and threading.current_thread() not in threads


async def test_an_answer_over_the_scan_limit_is_counted_with_its_size(rehearse, events):
    size = rehearsal.SCAN_MAX + 1
    rehearsal.sample(_answered(b" " * size), _response())
    rehearsal.sample(_answered(gzip.compress(b" " * size)), _response((b"content-encoding", b"gzip")))
    assert [(e["result"], e["answer_bytes"]) for e in await _rehearsed(events)] == [("too_large", size)] * 2


async def test_an_empty_answer_is_not_a_streamed_one(clients: AsyncClient, rehearse, events, monkeypatch):
    for answer in (_response(status=204), _response((b"content-length", b"0"))):
        rehearsal.sample(_answered(None), answer)
        await _drain()
    assert [e["result"] for e in await _rehearsed(events)] == ["no_identifier"] * 2


async def test_a_teams_own_tool_on_a_people_row_is_counted(clients: AsyncClient, rehearse, events):
    await _own_tool(clients, "myhunter", "https://api.hunter.io/v2")
    r = await clients.get("/call/myhunter/email-finder?domain=example.com")
    assert r.status_code == 200 and r.content == ANSWER
    (event,) = await _rehearsed(events)
    assert event["result"] == "not_whole" and event["endpoint_id"].startswith("hunter.")


@pytest.fixture
def scanned(monkeypatch):
    """The bytes each rehearsal was given."""
    bodies = []
    monkeypatch.setattr(rehearsal, "rehearse", lambda body, *a, **kw: bodies.append(body) or {"result": "no_identifier"})
    return bodies


async def test_a_charge_stripped_answer_is_rehearsed_as_the_caller_gets_it(
        clients: AsyncClient, rehearse, events, monkeypatch, scanned):
    monkeypatch.setattr(get_settings(), "strip_reported_charge", True)
    monkeypatch.setattr(call_service.reported_charge, "path_of", lambda ep: "response.credits")
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(PEOPLE | {"credits": 1}).encode()))
    r = await clients.get(CALL)
    await _drain()
    assert r.json() == PEOPLE and scanned == [r.content]


async def test_a_masked_own_key_answer_is_rehearsed_as_the_caller_gets_it(
        clients: AsyncClient, serve, rehearse, events, monkeypatch, scanned):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "echoes_credential", True)
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(PEOPLE | {"key": "OWN-TEST-KEY-123456"}).encode()))
    await clients.post("/secrets", json={"name": "tikhub", "value": "OWN-TEST-KEY-123456"})
    r = await clients.get(CALL)
    await _drain()
    assert r.json() == PEOPLE | {"key": "***"} and scanned == [r.content]


async def test_a_scan_error_changes_nothing_and_is_logged_by_type(
        clients: AsyncClient, rehearse, events, monkeypatch, caplog):
    def broken(*a, **kw):
        raise ValueError("jane@example.com")

    monkeypatch.setattr(answers, "sure_identifiers", broken)
    r = await clients.get(CALL)
    assert r.status_code == 200 and r.content == ANSWER
    (event,) = await _rehearsed(events)
    assert event.pop("ms") >= 0
    assert event == {"endpoint_id": EP, "result": "error", "answer_bytes": len(ANSWER), "sample_percent": 100}
    monkeypatch.setattr(rehearsal.rules, "applies", broken)
    assert (await clients.get(CALL)).content == ANSWER
    said = [r.getMessage() for r in caplog.records if "rehearse" in r.getMessage()]
    assert said == ["suppression rehearse failed: ValueError"] * 2


async def test_no_value_answer_key_or_team_in_any_event_or_log(
        clients: AsyncClient, rehearse, events, monkeypatch, caplog):
    caplog.set_level("DEBUG", logger="treg.suppression")
    odd = {"zzvendorkey": [{"full_name": "Jane Example", "email": "jane@example.com", "zzother": 4155550100,
                            "jane@example.com": 4155552671}, {"full_name": "Omar Example", "zzother": 1}]}
    monkeypatch.setattr(call_service, "relay", _fake_relay(200, json.dumps(odd).encode()))
    against = _listing(("email", "jane@example.com"))
    monkeypatch.setattr(suppression, "trusted_list", lambda: against)
    await clients.get(CALL)
    await _drain()
    (who, _, props, extra), = [e for e in events if e[1] == "optout_answer_rehearsed"]
    assert who == analytics.SERVER_DISTINCT_ID and extra == {}
    assert props["skipped_phones"]["other"] >= 1
    assert props["prefilter_hit"] is True
    written = json.dumps(props) + " ".join(r.getMessage() for r in caplog.records if r.name == "treg.suppression")
    for secret in ("jane", "Jane", "Omar", "zz", "4155", *(digest for _, digest in against[1])):
        assert secret not in written
    assert set(props) == {"endpoint_id", "result", "rows", "skipped_shared", "skipped_phones", "answer_bytes", "ms",
                          "cpu_ms", "sample_percent", "prefilter_state", "prefilter_hit", "prefilter_values",
                          "prefilter_ms"}


def test_a_one_word_name_is_its_own_reason():
    people = [{"name": "Jane", "email": "jane@example.com"}, {"name": "Omar", "email": "omar@example.com"}]
    assert _try(people) == {"result": "would_withhold", "reason": "no_name", "skipped_phones": {}}


def test_one_person_would_be_withheld_and_an_answer_naming_nobody_has_no_identifier():
    assert _try(PEOPLE["people"][0])["reason"] == "no_row"
    assert _try({"results": [], "total": 0})["result"] == "no_identifier"


def _phones(*numbers) -> list[dict]:
    names = ("Jane Example", "Omar Sample", "Lin Third", "Ana Fourth")
    return [{"full_name": name, "phone": number} for name, number in zip(names, numbers)]


@pytest.mark.parametrize("seed", range(5))
@pytest.mark.parametrize("written", [
    ("+1 415 555 2671", "(415) 555-2671", 4155552671),
    ("+33 6 12 34 56 78", "+33612345678", "0033612345678"),
    ("+7 912 345 67 89", "+79123456789", "89123456789"),
])
def test_the_listed_phone_has_every_key_staff_add_gives_it(written, seed):
    """The same phone is written three ways: with one key the other rows would stay, and the second
    scan would call the cut clean."""
    random.seed(seed)
    keys = staff_suppression.phone_keys(written[0])
    assert "".join(filter(str.isdigit, str(written[2]))).removeprefix("00") in keys
    assert _try(_phones(*written, None)) == {"result": "would_cut", "rows": 3, "skipped_shared": {}, "skipped_phones": {}}


@pytest.mark.parametrize("seed", range(5))
def test_a_number_valid_nowhere_is_listed_as_it_was_read(seed):
    random.seed(seed)
    assert _try(_phones("0000 123 4567", None))["result"] == "would_cut"


@pytest.mark.parametrize("seed", range(20))
def test_a_date_many_rows_share_is_never_the_listed_phone(seed):
    random.seed(seed)
    people = [{**person, "joined": "15-01-2024", "photo": "avatar@2x.png"} for person in PEOPLE["people"]]
    assert _try(people)["result"] == "would_cut"  # `every_row` if the date or the file name were picked


@pytest.mark.parametrize("seed", range(20))
def test_a_value_colleagues_share_is_never_the_listed_one(seed):
    random.seed(seed)
    people = [{**person, "company_email": "info@acme.example", "home_page_email": "hello@acme.example"}
              for person in PEOPLE["people"]]
    assert _try(people)["result"] == "would_cut"  # `every_row` if a shared email were picked


@pytest.mark.parametrize("shared, expected", [
    ({"company": {"id": 4155550100, "phone": "+1 212 555 0100"}},
     {"result": "would_cut", "rows": 1, "skipped_shared": {"phone": 1}}),
    ({"company": {"id": 4155550100}, "hq": 4155550188, "office": "info@acme.example"},
     {"result": "would_withhold", "reason": "left_over", "left_over": ["email"], "skipped_shared": {}}),
])
def test_each_reason_of_the_second_check_is_reported_and_what_it_skipped(shared, expected, monkeypatch):
    people = [{**person, **shared} for person in PEOPLE["people"]]
    monkeypatch.setattr(answers, "sure_identifiers", lambda *a, **kw: {("email", "jane@example.com")})
    found = _try(people)
    assert {key: value for key, value in found.items() if key != "skipped_phones"} == expected


def test_a_compressed_answer_is_opened_and_an_unreadable_one_is_counted():
    assert rehearsal.rehearse(gzip.compress(ANSWER), "gzip", frozenset())["result"] == "would_cut"
    for body, encoding in ((ANSWER, "br"), (b"\xff\xfe\x00", ""),
                           (gzip.compress(b" " * (8 * 1024 * 1024 + 1)), "gzip")):
        assert _counted(rehearsal.rehearse(body, encoding, frozenset())) == {"result": "unreadable"}


def test_a_phone_tools_answer_skips_no_phone():
    answer = [{"full_name": "Jane Example", "email": "jane@example.com", "value": 4155552671},
              {"full_name": "Omar Example", "value": 1}]
    assert _try(answer, phone_tool=True) == {"result": "would_cut", "rows": 1, "skipped_shared": {}}
    assert _try(answer)["skipped_phones"] == {"other": 1}


COMPANY_EMAILS = {"emails": ["jane@acme.example", "omar@acme.example"],
                  "valid_emails": ["jane@acme.example", "omar@acme.example"], "count": 2}


@pytest.mark.parametrize("capability, expected", [
    ("companies.emails.list", {"result": "would_cut_value", "values": 2}),
    ("companies.search", {"result": "would_cut_value", "values": 2}),
    ("people.emails.find", {"result": "would_withhold", "reason": "no_row"}),
    (None, {"result": "would_withhold", "reason": "no_row"}),
])
async def test_a_plain_list_is_cut_only_for_a_company_tool(rehearse, events, monkeypatch, capability, expected):
    monkeypatch.setitem(catalog_store.load().by_id[EP], "capability", capability)
    rehearsal.sample(_answered(json.dumps(COMPANY_EMAILS).encode()), _response())
    (event,) = await _rehearsed(events)
    assert {key: event[key] for key in expected} == expected


@pytest.mark.parametrize("result, body, encoding", [
    ("would_cut", ANSWER, ""), ("no_identifier", json.dumps({"results": []}).encode(), ""),
    ("unreadable", b"\xff\xfe\x00", ""), ("too_large", gzip.compress(b"[" + b" " * rehearsal.SCAN_MAX + b"]"), "gzip"),
], ids=lambda value: value if isinstance(value, str) else "")
def test_every_rehearsal_reports_its_cpu_time(result, body, encoding):
    found = rehearsal.rehearse(body, encoding, frozenset())
    assert found["result"] == result and isinstance(found["cpu_ms"], int) and found["cpu_ms"] >= 0


def test_the_cpu_time_is_the_scans_own(monkeypatch):
    def busy(*a):
        started = time.thread_time()
        while time.thread_time() - started < 0.05:
            pass
        return {"result": "no_identifier"}

    monkeypatch.setattr(rehearsal, "_scan", busy)
    assert rehearsal.rehearse(ANSWER, "", frozenset())["cpu_ms"] >= 50


KEY = b"made-up-test-key"


def _listing(*people: tuple[str, str]) -> rehearsal.Against:
    """The key and digests a list holding `people` (kind, value) has, as staff add stores them."""
    return KEY, frozenset((kind, rules.digest(KEY, kind, norm))
                          for kind, value in people for norm in staff_suppression.keys(kind, value))


def _prefilter(answer, *people: tuple[str, str], slug_fields: frozenset[str] = frozenset(),
               phone_tool: bool = False) -> dict:
    body = json.dumps(answer).encode()
    found = rehearsal.rehearse(body, "", slug_fields, phone_tool=phone_tool, against=_listing(*people))
    assert found["prefilter_state"] == "ok" and isinstance(found["prefilter_ms"], float)
    return found


def test_the_prefilter_finds_no_one_and_the_row_rule_still_runs():
    found = _prefilter(PEOPLE, ("email", "nobody@example.com"))
    assert found["prefilter_hit"] is False and found["prefilter_values"] == 2
    assert found["result"] == "would_cut"


@pytest.mark.parametrize("answer, person, slug_fields", [
    (PEOPLE, ("email", "Omar@Example.com"), frozenset()),
    ([{"full_name": "Jane Example", "profile": "jane-example-1"}, {"full_name": "Omar Example", "profile": "omar"}],
     ("linkedin", "https://www.linkedin.com/in/jane-example-1"), frozenset({"profile"})),
    (_phones("(415) 555-2671", "+1 415 555 0100"), ("phone", "+14155552671"), frozenset()),
    (_phones("+33 6 12 34 56 78", None), ("phone", "0033612345678"), frozenset()),
], ids=["email", "linkedin_slug", "phone_us", "phone_fr"])
def test_the_prefilter_finds_a_listed_person_however_the_answer_writes_them(answer, person, slug_fields):
    found = _prefilter(answer, person, slug_fields=slug_fields)
    assert found["prefilter_hit"] is True and found["prefilter_values"] >= 1


def test_the_prefilter_stops_at_the_first_listed_value():
    many = {"people": [{"full_name": f"Person {n} Example", "email": f"p{n}@example.com"} for n in range(50)]}
    assert _prefilter(many, ("email", "p0@example.com"))["prefilter_values"] <= 50
    assert _prefilter(many, ("email", "nobody@example.com"))["prefilter_values"] == 50


@pytest.mark.parametrize("answer, slug_fields, phone_tool", [
    (PEOPLE, frozenset(), False),
    (_phones("+1 415 555 2671", "(415) 555-2671", 4155552671, None), frozenset(), False),
    ({"data": json.dumps(PEOPLE), "contact": {"mobile": "+44 20 7946 0958"}}, frozenset(), False),
    ([{"full_name": "Jane Example", "profile": "jane-example-1", "linkedin_url": "linkedin.com/in/jane-x"}],
     frozenset({"profile"}), False),
    ({"value": 4155552671, "other": "call 020 7946 0958"}, frozenset(), True),
    (COMPANY_EMAILS, frozenset(), False),
    ({"jane@example.com": {"full_name": "Jane Example"}}, frozenset(), False),
], ids=["emails", "phones", "nested_json", "linkedin", "phone_tool", "plain_list", "naming_key"])
def test_the_prefilter_reads_every_value_the_row_rule_asks_about(answer, slug_fields, phone_tool):
    """Enforce skips the row rule when the prefilter finds no one, so it must never read fewer values."""
    text = json.dumps(answer)
    asked: set[tuple[str, str]] = set()
    answers.remove(text, slug_fields, lambda *one: asked.add(one) or False, lambda _: set(), phone_tool=phone_tool)
    assert asked and asked <= answers.identifiers(text, slug_fields, phone_tool=phone_tool)


def test_with_no_trusted_list_the_prefilter_says_so_and_nothing_raises():
    assert rehearsal.prefilter(json.dumps(PEOPLE), frozenset(), False, None) == {"prefilter_state": "no_list"}


def test_too_large_and_unreadable_answers_have_no_prefilter_numbers():
    against = _listing(("email", "jane@example.com"))
    for body, encoding in ((b"\xff\xfe\x00", ""), (gzip.compress(b"[" + b" " * rehearsal.SCAN_MAX + b"]"), "gzip")):
        assert not any(key.startswith("prefilter") for key in rehearsal.rehearse(body, encoding, frozenset(),
                                                                                  against=against))


def test_the_trusted_list_is_the_one_a_people_request_is_checked_against(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "suppression_enabled", False)
    assert suppression.trusted_list() is None
    monkeypatch.setattr(settings, "suppression_enabled", True)
    monkeypatch.setattr(settings, "suppression_key", KEY.decode())
    assert suppression.trusted_list() is None
    held = _listing(("email", "jane@example.com"))[1]
    monkeypatch.setattr(suppression, "_list", suppression._List())
    suppression._list.digests, suppression._list.loaded, suppression._list.loaded_at = held, True, suppression._clock()
    assert suppression.trusted_list() == (KEY, held)
    suppression._list.key_ok = False
    assert suppression.trusted_list() is None
    suppression._list.key_ok, suppression._list.loaded_at = True, -1e9
    assert suppression.trusted_list() is None


async def test_a_sampled_answer_is_checked_against_the_live_list(rehearse, events, monkeypatch):
    monkeypatch.setattr(suppression, "trusted_list", lambda: _listing(("email", "omar@example.com")))
    rehearsal.sample(_answered(ANSWER), _response())
    (event,) = await _rehearsed(events)
    assert {key: event[key] for key in ("prefilter_state", "prefilter_hit")} == {"prefilter_state": "ok",
                                                                                  "prefilter_hit": True}
    assert isinstance(event["prefilter_values"], int) and isinstance(event["prefilter_ms"], float)


def test_the_prefilter_reads_a_bare_handle_under_a_field_the_row_declares_linkedin(monkeypatch):
    row = {"id": "x.verify", "people_data": True, "input": {"queryParams": {
        "social_url": {"type": "string", "linkedin": True}}}}
    monkeypatch.setitem(catalog_store.load().by_id, row["id"], row)
    suppression.reset()
    fields = suppression.slug_fields(row)
    answer = [{"full_name": "Jane Example", "social_url": "jane-example-1"},
              {"full_name": "Omar Example", "social_url": "omar-example-2"}]
    found = _prefilter(answer, ("linkedin", "https://www.linkedin.com/in/jane-example-1"), slug_fields=fields)
    assert found["prefilter_hit"] is True
    assert _prefilter(answer, ("linkedin", "https://www.linkedin.com/in/jane-example-1"))["prefilter_hit"] is False
    suppression.reset()
