"""`as_valid_unicode`: each lone surrogate reads as `?`, one character for one, and a text
that holds none is answered as it is. A defect these fail on: a valid text copied at
every call, and an offset moved by the replacement."""

from server.core.hashing import as_valid_unicode, valid_unicode


def test_a_text_without_a_lone_surrogate_is_answered_as_it_is() -> None:
    for text in ("plain", "naïve café", ""):
        assert as_valid_unicode(text) is text


def test_each_lone_surrogate_reads_as_one_question_mark() -> None:
    text = "fi\ud800xed \udfff"
    fixed = as_valid_unicode(text)
    assert fixed == "fi?xed ?" and len(fixed) == len(text) and valid_unicode(fixed)
