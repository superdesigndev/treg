"""Which job descriptors name a tool as their poll or their result fetch (`async_references`).

The call path reads it on every platform call to decide whether the caller must own the job, so a
missing reference would let one team read another's job.
"""

from treg.domain.catalog import store


def _submit(eid: str, provider: str, **descriptor) -> dict:
    return {"id": eid, "provider": provider, "async": descriptor}


def test_a_tool_is_found_by_its_own_provider_in_catalog_order():
    task, page = {"name": "task_id", "in": "queryParams"}, {"name": "id", "in": "body"}
    cat = store.Catalog(endpoints=[
        _submit("a.one", "a", poll={"endpoint": "a.read", "param": task},
                result={"fetch": "a.read", "fetch_param": page}),
        _submit("a.two", "a", poll={"endpoint": "a.read", "param": page}),
        _submit("b.one", "b", poll={"endpoint": "a.read", "param": task}),
        _submit("a.no-param", "a", poll={"endpoint": "a.other"}, result={"fetch": "a.other"}),
        {"id": "a.read", "provider": "a"},
        {"id": "a.other", "provider": "a", "async": None},
    ])
    assert cat.async_references("a", "a.read") == [("poll", task), ("fetch", page), ("poll", page)]
    assert cat.async_references("b", "a.read") == [("poll", task)]
    assert cat.async_references("a", "a.other") == cat.async_references("a", "a.one") == []


def test_a_poll_and_a_fetch_through_two_tools_are_kept_apart():
    task, file = {"name": "task_id", "in": "queryParams"}, {"name": "file_id", "in": "queryParams"}
    cat = store.Catalog(endpoints=[_submit("a.one", "a", poll={"endpoint": "a.poll", "param": task},
                                           result={"fetch": "a.file", "fetch_param": file})])
    assert cat.async_references("a", "a.poll") == [("poll", task)]
    assert cat.async_references("a", "a.file") == [("fetch", file)]


def test_a_caller_changing_its_list_does_not_change_the_catalog():
    param = {"name": "task_id"}
    cat = store.Catalog(endpoints=[_submit("a.one", "a", poll={"endpoint": "a.read", "param": param})])
    cat.async_references("a", "a.read").clear()
    assert cat.async_references("a", "a.read") == [("poll", param)]


def test_each_loaded_catalog_answers_from_its_own_rows():
    param = {"name": "task_id"}
    before = store.Catalog(endpoints=[{"id": "a.read", "provider": "a"}])
    assert before.async_references("a", "a.read") == []
    after = store.Catalog(endpoints=[_submit("a.one", "a", poll={"endpoint": "a.read", "param": param})])
    assert after.async_references("a", "a.read") == [("poll", param)]
