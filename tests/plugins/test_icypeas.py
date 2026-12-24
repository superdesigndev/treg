import pytest

from treg.domain.plugins import Answer, Request, icypeas


def _post(body: object) -> Request:
    return Request(method="POST", query={}, body=body)


def _answer(doc: object) -> Answer:
    return Answer(status=200, headers={}, raw=b"", body=doc)


@pytest.mark.parametrize(("body", "held"), [
    ({"task": "email-verification", "data": [["a"]] * 3}, {"tested": 3}),
    ({"task": "email-search", "data": [["a"]] * 3}, {"found": 3}),
    ({"task": "other", "data": [["a"]]}, {"found": 1}),
    ({"task": "email-verification", "data": []}, {"found": 5000}),
    ({"task": "email-search", "data": [["a"]] * 5001}, {"found": 5000}),
    ({"task": "email-search", "data": 2.5}, {"found": 2.5}),
    ({"task": "email-search", "data": True}, {"found": 5000}),
    ({"task": "email-search"}, {"found": 5000}),
    ([1], {"found": 5000}),
])
def test_bulk_rows_holds_each_row_at_its_task_rate(body, held):
    assert icypeas.bulk_rows(_post(body)) == held


@pytest.mark.parametrize(("files", "billed"), [
    ([{"task": "email-search", "found": 3, "done": 7}], {"found": 3.0, "tested": 0.0}),
    ([{"task": "email-verification", "found": 3, "done": 7}], {"found": 0.0, "tested": 7.0}),
    ([{"task": "email-search", "found": 1}, {"task": "domain-search", "found": 2},
      {"task": "email-verification", "done": 3}], {"found": 3.0, "tested": 3.0}),
    ([{"task": "email-verification", "done": "0.500"}], {"found": 0.0, "tested": 0.5}),
    ([{"task": "email-search", "found": "x"}], None),
    ([{"task": "email-search", "found": -1}], None),
    ([{"task": "other", "found": 3}], None),
    ([], None),
])
def test_bulk_billed_reads_the_first_file_of_each_task(files, billed):
    assert icypeas.bulk_billed(_post({}), _answer({"files": files})) == billed


@pytest.mark.parametrize(("doc", "missed"), [
    ({"status": "FOUND"}, False), ({"status": "NOT_FOUND"}, True), ({"status": None}, True), ({}, True),
    ([{"status": "NOT_FOUND"}], False), (None, False),
])
def test_not_found_is_an_answer_without_a_found_status(doc, missed):
    assert icypeas.not_found(None, _answer(doc)) is missed
