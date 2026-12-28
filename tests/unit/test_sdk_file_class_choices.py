"""A guarded result belongs to the class named in the question."""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from tests.unit.test_sdk_file_scoped_pairs import _COMMIT, _PAIR, _catalog, _listing

_PAGE = """class OrderPage:
    def submit(self):
        return self.dispatch()
"""
_ROUTER = """class JobRouter:
    async def deliver(self, job):
        await job.open()
        reply = self.callback(job)
        # The callback can return the final value immediately.
        if not isinstance(reply, Receipt):
            reply = await reply
        return reply
"""
_UPLOAD = """class Upload:
    @property
    def max_content_length(self):
        if self._max_content_length is not None:
            return self._max_content_length
        if not current_app:
            return super().max_content_length
        return current_app.config["MAX_CONTENT_LENGTH"]

    @max_content_length.setter
    def max_content_length(self, value):
        self._max_content_length = value
"""
_SETUP = "We switched a test to OrderPage and our synchronous callback still works. "
_AWAIT = "How does JobRouter decide whether to await the callback's result?"
_LIMIT = (
    "In an OrderPage test I set the upload's size limit to None and still got a 422. "
    "How does Upload choose between a per-upload cap and the application's body size limit?"
)


@pytest.mark.parametrize(
    ("query", "source"),
    [
        (_SETUP + _AWAIT, _ROUTER),
        (
            _AWAIT + " My OrderPage returns a receipt.",
            "import inspect\n\n"
            + _ROUTER.replace(
                "not isinstance(reply, Receipt)", "inspect.isawaitable(reply)"
            ).replace("reply = await reply", "return await reply"),
        ),
        (_LIMIT, _UPLOAD),
        (
            _LIMIT.replace("application's body", "account's packet"),
            _UPLOAD.replace("current_app", "account")
            .replace("content", "packet")
            .replace("CONTENT", "PACKET"),
        ),
    ],
)
def test_a_guarded_return_selects_the_direct_owner(query: str, source: str) -> None:
    files = {_PAIR[0]: _PAGE, _PAIR[1]: source}
    catalog = _catalog(_listing(files))
    read = Mock(return_value=files)
    lazy = catalog.defer_sources(read, expected_commit=_COMMIT)
    eager = catalog.with_sources(files, expected_commit=_COMMIT)
    assert eager and lazy
    assert not catalog.shortlist(query, expected_commit=_COMMIT)
    assert catalog.source_paths_for(query, expected_commit=_COMMIT) == _PAIR
    assert not lazy.shortlist(query, expected_commit="b" * 40)
    read.assert_not_called()
    for local in lazy, eager:
        assert local.shortlist(query, expected_commit=_COMMIT) == (_PAIR[1],)
    read.assert_called_once_with(_COMMIT, _PAIR)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("self.callback(job)", "self.other(job)"),
        ("class JobRouter:", "isinstance = other\nclass JobRouter:"),
        ("deliver(self, job)", "deliver(self, job, isinstance)"),
        ("await job.open()", "(self := job)"),
        ("deliver(self, job)", "deliver(other, self, job)"),
        ("isinstance(reply", "isinstance(job"),
        ("reply = await reply", "reply = await job"),
        ("reply = await reply", "other = await reply"),
        ("return reply", "return job"),
        ("if not isinstance(reply, Receipt)", "if True"),
        ("reply = await reply", "return 'reply = await reply'"),
        ("reply = await reply", "pass\n        reply = await reply"),
        ("reply = await reply", "async def nested():\n                reply = await reply"),
    ],
)
def test_the_same_call_result_must_be_tested_awaited_and_returned(old: str, new: str) -> None:
    files = {_PAIR[0]: _PAGE, _PAIR[1]: _ROUTER.replace(old, new)}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local and not local.shortlist(_SETUP + _AWAIT, expected_commit=_COMMIT)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("@property", "@other"),
        ("class Upload:", "property = other\nclass Upload:"),
        ("max_content_length(self)", "max_content_length(self, *, current_app)"),
        ("is not None", "is None"),
        ("return self._max_content_length", "return self._other"),
        ("return super().max_content_length", "return super().other"),
        ("MAX_CONTENT_LENGTH", "MAX_OTHER_LENGTH"),
        ("current_app.config", "account.config"),
        ("_max_content_length = value", "_other = value"),
        ("@max_content_length.setter", "@other.setter"),
    ],
)
def test_the_guard_getter_setter_and_configuration_must_agree(old: str, new: str) -> None:
    files = {_PAIR[0]: _PAGE, _PAIR[1]: _UPLOAD.replace(old, new)}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local and not local.shortlist(_LIMIT, expected_commit=_COMMIT)


@pytest.mark.parametrize("query, source", [(_SETUP + _AWAIT, _ROUTER), (_LIMIT, _UPLOAD)])
def test_the_class_and_all_participating_methods_need_matching_spans(
    query: str, source: str
) -> None:
    files = {_PAIR[0]: _PAGE, _PAIR[1]: source}
    for index in range(len(_listing(files)[1]["declarations"])):
        rows = _listing(files)
        rows[1]["declarations"][index]["start_line"] += 1
        local = _catalog(rows).with_sources(files, expected_commit=_COMMIT)
        assert local and local.shortlist(query, expected_commit=_COMMIT) != (_PAIR[1],)


@pytest.mark.parametrize(
    "query",
    [
        "Show the OrderPage caller. " + _AWAIT,
        _SETUP.replace("our synchronous callback still works", "I need its source") + _AWAIT,
        _SETUP + _AWAIT.replace("result?", "result and store it?"),
        _SETUP + _AWAIT.replace("result?", "result in another branch?"),
        _SETUP + _AWAIT.replace("result?", "result in tests?"),
    ],
)
def test_a_second_request_or_scope_keeps_its_own_class(query: str) -> None:
    files = {_PAIR[0]: _PAGE, _PAIR[1]: _ROUTER}
    local = _catalog(_listing(files)).with_sources(files, expected_commit=_COMMIT)
    assert local and local.shortlist(query, expected_commit=_COMMIT) != (_PAIR[1],)
