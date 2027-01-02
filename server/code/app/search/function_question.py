"""Recognize behavior questions and match named functions in a set of results."""

from __future__ import annotations

import re

from server.code.app.answer_excerpts import asks_for_named_callers, called_names, named_targets
from server.code.app.answers_entry import _MAX_CONTEXT_UNITS
from server.code.app.search.priors import _noise_path, asks_for_implementation, query_names_file
from server.code.domain.anchor import bare_name, pathless, unnumbered
from server.code.domain.extract.chunker import continuation_prefixes
from server.code.domain.extract.lang_python import def_paths_of_scope
from server.code.domain.extract.tokenize import _MAX_TOKENS, code_tokens
from server.code.domain.idents import spelled_names
from server.code.domain.index.question_kind import asks_about_behavior
from server.code.domain.index.test_conventions import is_test_unit_path
from server.code.domain.python_names import import_forms
from server.code.domain.units import CodeUnit
from server.settings import settings

_RESULT_QUESTION = re.compile(r"(?:^|[.?!]\s+)(?:what|which|does|do|will|would|can)\b", re.I)
_SUBJECT_REQUEST = (
    r"\b(?:which|what|list|identify|name|show)\s+(?:(?:other|class|public|private|the)\s+){0,2}"
)
_CALLABLE_SUBJECT = r"(?:functions?|methods?|components?|routines?|handlers?|wrappers?)\s+\w+"
_OTHER_SUBJECT = re.compile(_SUBJECT_REQUEST + _CALLABLE_SUBJECT, re.I)
_WRAPPED = re.compile(
    r"\b(?:wrap(?:s|ping)?|returns?(?:\s+the\s+result\s+of)?|"
    r"depend(?:s|ing)?\s+on|delegat(?:e[sd]?|ing)\s+to|"
    r"(?:forwards?|pass(?:es)?|routes?|sends?|dispatch(?:es)?)\s+(?:[\w-]+\s+){0,6}to)\s+"
    r"['`\"]?(?:\w+(?:\.|::|->))*(\w+)\b",
    re.I,
)
_INPUT_SUBJECT = re.compile(
    r"\b(?:i|we|you|it)\s+(?:(?:\w+ly|can|could|should|would|may|must|will|just|then)\s+){0,3}$",
    re.I,
)
_LOOKUP = re.compile(
    r"\b(?:where|files?|paths?|locate|find|(?:define|declare|export)[ds]?|"
    r"callers?|references?|signatures?)\b",
    re.I,
)
_QUALIFIED_CALL = re.compile(r"(?<![\w.:])(?:\w+(?:\.|::))+(\w+)\s*\(")
_LEAF = re.compile(r"\b\w+\b(?!\s*(?:\.|::|->)\w)")
_PATH_ARGUMENT = re.compile(r"""\s*(['"])([\w./-]+\.\w+)\1\s*\)""")
_LOCATION = re.compile(
    r"\b(?:director(?:y|ies)|locations?|folders?|(?:file|path)names?|modules?)\b", re.I
)
_TEST_CONTEXT = re.compile(r"\b(?:test|testing)\b", re.I)
_ASSERTION = re.compile(r"\b(?:assert(?:s|ed|ing)?|assertions?)\b", re.I)
_TEST_REQUEST = re.compile(
    r"\b(?:write|writing|list|show|find|locate|add|create|update|provide|generate)\s+"
    r"(?:\w+\s+){0,3}tests?\b",
    re.I,
)


def excerpt_question(query: str) -> str | None:
    """Keep a literal path from supplying an owner when selecting source after ranking."""
    call = _QUALIFIED_CALL.search(query)
    if (
        not call
        or not (argument := _PATH_ARGUMENT.match(query, call.end()))
        or not query_names_file(argument[2])
    ):
        return query
    # Another target need not appear among the results. An option assignment
    # in the question can still describe the conditions of this call.
    outside = query[: call.start()] + " " + query[argument.end() :]
    rest = query[: argument.start(2)] + query[argument.end(2) :]
    question = re.sub(r"\b\w+\s*=(?!=)", "", rest)
    owner, _ = spelled_names(call[0], 1)
    if (
        not owner
        or len(owner[0]) < 2
        or owner[0][-1] != call[1]
        or called_names(outside)
        or spelled_names(question, 2)[0] != owner
        or _LOOKUP.search(outside)
        or any(
            _LOCATION.search(part)
            for part in re.split(r"(?<=[.?!])\s+", outside)
            if "?" in part or re.search(r"\b(?:list|show|give|name|identify|tell)\b", part, re.I)
        )
        or _asks_for_its_callers(outside)
        or not asks_for_implementation(rest)
        or not asks_about_behavior(question)
    ):
        return None
    return question


def _pronouns(text: str) -> str:
    # The setup can name the method while a later request uses a pronoun.
    return re.sub(r"\b(?:this|that|the)\s+(?:method|function|call)\b", "it", text, flags=re.I)


def asks_for_wrapper(text: str, name: str) -> bool:
    # Match the object of a verb in the request, regardless of how the
    # caller is described. An earlier setup can itself describe a call.
    parts = re.split(r"(?<=[.?!])\s+", _pronouns(text))
    requests = [part for part in parts if part.endswith("?")]
    for part in requests or parts:
        for match in _WRAPPED.finditer(part):
            # "What happens if I pass None to f?" describes the input.
            # In "Does it wrap it?" the first pronoun names the subject.
            if _INPUT_SUBJECT.search(part, 0, match.start()):
                continue
            if match[1].casefold() == name.casefold():
                return True
            # In "Does f(x) wrap it?" the pronoun can name the input.
            if match[1].lower() == "it" and not re.search(rf"\b{re.escape(name)}\b", part):
                return True
    return False


def _asks_for_its_callers(text: str) -> bool:
    return asks_for_named_callers(_pronouns(text), "it")


def method_state_target(query: str, symbols: list[str], fields: set[str]) -> int | None:
    """A setup call can explain both a later observation and a field it sets."""
    setup, *requests = re.split(r"(?<=[.?!])\s+", query.strip())
    call = _QUALIFIED_CALL.search(setup)
    if (
        not requests
        or not call
        # A first-person request for callers can also name the method and its input.
        or not re.fullmatch(
            r"(?:(?:I|we)\s+(?:use|call|invoke|await)|"
            r"(?:my|our)(?:\s+\w+)+\s+(?:uses|calls|invokes|awaits))\s+",
            setup[: call.start()],
            re.I,
        )
        or _LOOKUP.search(setup)
        or _LOCATION.search(setup)
        or re.search(
            r"\b(?:list|show|tell|give|identify|which|what|who|how|when|why)\b", setup, re.I
        )
    ):
        return None
    owner, _ = spelled_names(call[0], 1)
    if not owner or len(owner[0]) < 2 or not (argument := _PATH_ARGUMENT.match(setup, call.end())):
        return None
    setup = setup[: argument.start(2)] + setup[argument.end(2) :]
    if called_names(_QUALIFIED_CALL.sub(" ", setup, count=1)) or _asks_for_its_callers(setup):
        return None
    # The setup's qualified name can mask a second, unqualified call with
    # the same spelling. Single-letter names also matter here.
    page_names = {bare_name(symbol) for symbol in symbols}
    if not page_names.isdisjoint(called_names(" ".join(requests))):
        return None
    other_names = page_names - {owner[0][-2], call[1]}
    observed = False
    asked = False
    questions = []
    for part in requests:
        # Only a separate condition can precede the question. A request for
        # callers or another method can refer to code missing from the page.
        question = re.fullmatch(
            r"(?:(?:if|when|in|given)\b[^?]*,\s*)?(what (?:will|would|is|does)\b[^?]*\?)",
            part,
            re.I,
        )
        if (
            not question
            or _LOOKUP.search(question[1])
            or _asks_for_its_callers(part)
            or not other_names.isdisjoint(re.findall(r"\w+", part))
        ):
            return None
        names, _ = spelled_names(part, settings.code_search_places_query_max_words + 1)
        if any(len(parts) > 1 for parts in names) or called_names(part[: question.start(1)]):
            return None
        if called_names(question[1]):
            if _LOCATION.search(part) or not re.fullmatch(
                r"what (?:will|would|does) \w+\(\) [^()]*\bafter\b[^()]*", question[1], re.I
            ):
                return None
            observed = True
        else:
            # Require the attribute as the subject. A mention in a question
            # about another object's state does not identify this method.
            subject = re.fullmatch(
                r"what (?:will|would) (?:(?:the|my|its) )?(?:(\w+)(?:['’]s)? )?(\w+) be"
                r"(?:\s+(?:if|when|after|before|once|unless)\s+[^?()]*)?\?",
                question[1],
                re.I,
            )
            if (
                not subject
                or subject[2] not in fields
                or (subject[1] or "").lower()
                not in {"", "instance", "object", owner[0][-2].lower()}
                or _LOCATION.search(part[: question.start(1)] + subject[0][subject.end(2) :])
            ):
                return None
            asked = True
        questions.append(question[1])
    if not asked or not observed or not asks_for_implementation(" ".join([setup, *requests])):
        return None
    target = named_function(symbols, " ".join([setup, *questions]))
    if target is not None and bare_name(symbols[target]) == call[1]:
        return target
    return None


def _test_scenario(query: str) -> tuple[str, str] | None:
    """A test can supply the inputs to a later question about a method."""
    parts = re.split(r"(?<=[.?!])\s+", query.strip())
    boundary = next((i for i, part in enumerate(parts) if "?" in part), 0)
    if not boundary or not parts[-1].endswith("?"):
        return None
    setup, request = " ".join(parts[:boundary]), " ".join(parts[boundary:])
    call = _QUALIFIED_CALL.search(setup)
    # Infer the target from setup only when the question leaves it implicit.
    # An explicit target may be absent from the returned page.
    if not call or called_names(_QUALIFIED_CALL.sub(" ", query, count=1)):
        return None
    if any(spelled_names(s, 1)[0] for s in parts[boundary:] if s.endswith("?")):
        return None
    # A class name like TestConnection can itself imply test intent. Keep
    # file names, docs requests and other explicit targets in the guard.
    rest = _TEST_CONTEXT.sub("", _QUALIFIED_CALL.sub("(", setup))
    if (
        not re.search(r"\b(?:my|our|I|we)\b", setup, re.I)
        or not _TEST_CONTEXT.search(setup)
        or _TEST_REQUEST.search(setup)
        or query_names_file(setup)
        or _ASSERTION.search(request)
        or not asks_for_implementation(rest)
        or _LOOKUP.search(re.sub(r"\b\w+\s*=(?!=)", "", rest))
        or not asks_for_implementation(request)
        or _LOOKUP.search(request)
    ):
        return None
    if _asks_for_its_callers(f"{rest} {request}"):
        return None
    return request, call[1]


def _implementation_request(text: str) -> bool:
    # A long setup can leave an explicit request for tests or documentation
    # outside the prefix used for general ranking.
    tokens = code_tokens(text)
    return len(tokens) < _MAX_TOKENS and asks_for_implementation(text, intent=frozenset(tokens))


_QUOTED_INPUT = re.compile(r"""`[^`\n]*`|"(?:\\.|[^"\\\n])*"|(?<!\w)'[^'\n]*'(?!\w)""")
_REQUEST = re.compile(
    r"\b(?:how|what|which|where|who|why|when(?=\s+(?:do|does|will|would|are|is)\b))\b"
    r"|(?:^|,\s*)(?:is|are|does|do|can|will|would)\b"
    r"|^(?:(?:please|also|then)\s+)*(?:find|locate|list|show|name|identify|give|"
    r"cite|include|provide|write|add|point|link|trace|direct|check|open|read|see|"
    r"walk|summarize|explain|describe)\b",
    re.I,
)
_OBSERVATION = re.compile(
    r"\b(?:(?:will|would)(?!\s+you\b)|after|before|happens?|results?|outputs?|values?|"
    r"states?|objects?|fields?|actions?|order|branch(?:es)?|bytes?|strings?|errors?|exceptions?|"
    r"return(?:s|ed)?|rais(?:e[sd]?|ing)|throws?|thrown|prints?|emits?|reach(?:es)?|"
    r"runs?|remains?|changes?|yields?|receives?|see|get|observe|accepts?|rejects?|"
    r"share[ds]?|contains?|produces?|generates?|reports?|comes? back|"
    r"how (?:long|far|often|many|much|soon)|(?:which|what) (?:[\w-]+ ){1,4}(?:do|does)|"
    r"what (?:is|are) (?:[\w-]+ ){1,6}(?:on|in) (?:the|that|this|my|its))\b",
    re.I,
)
# A path can be a result, and a method can be selected at runtime.
_OUTPUT_SUBJECT = re.compile(
    r"\b(?:what|which) (?:"
    r"(?:paths?|(?:file|path)names?)(?= (?:do|does|will|would) (?:[\w.()]+ ){1,6}"
    r"(?:use|return|generate|produce))|"
    r"(?:methods?|functions?|handlers?|class(?:es)?)(?= (?:is in|are in|(?:on (?:the )?\w+ )?runs?|"
    r"(?:do|does|will|would) (?:[\w.()]+ ){1,6}(?:return|list|report|choose|select))))\b",
    re.I,
)
_SOURCE_SUBJECT = (
    r"(?:\b(?:which|what)|(?:^|,\s*|\b(?:and|or|also|please)\s+)(?:list|identify|name|show))"
    r"\s+(?:(?:other|class|public|private|the)\s+){0,2}"
)
_RUNTIME_CONDITION = re.compile(
    r"^(?:(?:if|when|once|after|before)\s+(?:(?:I|we)\s+"
    r"(?:call|invoke|disable|enable|restart|reload|reset|send|run)\b|\w+\s*\()|"
    r"with\s+(?:[\w-]+\s+){1,4}(?:enabled|disabled|on|off)\b)",
    re.I,
)
_EVIDENCE = re.compile(
    r"\b(?:links?|citations?|cite|call sites?|references?|lines?|locations?|sources?)\b", re.I
)
_EXTRA_REQUEST = re.compile(
    r"^(?:(?:please|also|then) +)*(?:(?:I|we) (?:need|want|would like)|return) +"
    r"(?:(?:the|a|an|its|their|both|all|exact|full|relevant|corresponding|"
    r"source|relative|absolute) +){0,5}"
    r"(?:files?|paths?|callers?|call sites?|tests?|references?|locations?|definitions?|"
    r"declarations?|line numbers?|citations?|links?|signatures?|modules?|(?:file|path)names?)\b",
    re.I,
)


def result_subject(text: str) -> str:
    # A caller can receive a result. A request for callers needs locations.
    return re.sub(
        r"\b(?:(?:returns?|returned|sends?|sent|passes|passed|yields?|propagates?) "
        r"(?:\w+ ){0,3}to (?:a |the )?caller|reach(?:es)? (?:a|the) caller|"
        r"(?:a|the) caller(?= (?:gets?|receives?|sees?|observes?)))\b(?! of\b)",
        "it",
        text,
        flags=re.I,
    )


def _source_lookup(text: str) -> bool:
    from server.code.app.search.preview import _OTHER_INTENT

    subject = result_subject(text)
    if (
        _OTHER_INTENT.search(subject)
        or re.fullmatch(r"what is an? [\w-]+\??", subject, re.I)
        or not _implementation_request(subject)
        or re.search(
            r"\b(?:definitions?|declarations?|line numbers?|responsible for)\b", subject, re.I
        )
    ):
        return True
    # In "what happens if a worker calls it?", the call supplies the input.
    target = re.sub(
        r"\b(?:if|unless|after|before|once|(?<=happens )when)\b[^?;]*?"
        r"(?=\b(?:and|or|then|what|which|where|who|show|find|list|locate)\b|[?;]|$)",
        " ",
        _OUTPUT_SUBJECT.sub("result", subject),
        flags=re.I,
    )
    # "Which services call pop?" and "Which services call it?" ask for
    # the same locations. Keep conditional calls as example inputs.
    if re.search(
        _SOURCE_SUBJECT + r"(?:(?!(?:when|does|do|will|would|can|get|receive|I|we)\b)[\w-]+ +){1,5}"
        r"(?:calls?|calling|uses?|invokes?|references?|implements?)\s+(?!(?:and|or)\b)\w",
        target,
        re.I,
    ):
        return True
    # Check the original wording too. Replacing "the call" with "it" hides
    # an explicit request for "the call sites".
    pronouns = _pronouns(target)
    return bool(
        _LOOKUP.search(target)
        or re.search(r"\b(?:called|invoked|referenced|used)\b", target, re.I)
        or _LOCATION.search(target)
        or re.search(_SOURCE_SUBJECT + rf"(?:class(?:es)?\b|{_CALLABLE_SUBJECT})", target, re.I)
        or asks_for_named_callers(target, "it")
        or (pronouns != target and asks_for_named_callers(pronouns, "it"))
    )


_TEST_READING = re.compile(
    r"\bcan (?:my|our) test (?=(?:read|observe|see|get) from (?:the )?[\w.]+"
    r"(?:\?$|,? and (?:what|which|how)\b))",
    re.I,
)
# A request for locations can be a separate sentence with no verb.
# Apply the observation rules only when the whole question is unambiguous.
_OTHER_TARGET = re.compile(
    r"\b(?:files?|paths?|callers?|tests?|definitions?|declarations?|signatures?|"
    r"examples?|implementations?|docs?|documentation|usages?|invocations?|uses of|"
    r"occurrences?|snippets?|call[ -]?sites?|want|need|would like|prefer|requests?|calls? to|"
    r"search|locate|list all|show|provide|include|omit|skip|without|no code|"
    r"places?|look(?:ing)? for|grep|(?:who|what|which|that) (?:calls?|uses?|invokes?)|"
    r"(?:can|could|will|would) you|please|"
    r"(?:all|its|the|every) (?:uses?|calls?))\b",
    re.I,
)


def _observation_only(prose: str, parts: list[str]) -> bool:
    last = parts[-1]
    if not last.endswith("?") or not re.search(r"\b(?:find|test)\b", last, re.I):
        return False
    # Accept a setup before the question. A separate command, restriction
    # or abbreviated request should retain the original search mode.
    if any(
        not re.match(
            r"(?:(?:I|we) (?:run|use|set|call|invoke|create|pass|start|have|load|define)|"
            r"it|my|our|the|a|an|in|on|for|with|given|when|if|after|before)\b",
            part,
            re.I,
        )
        or re.search(r"(?<!\.)\bfind\b(?! (?:takes|accepts|is)\b)", part, re.I)
        for part in parts[:-1]
    ):
        return False
    rest = _TEST_READING.sub("can I ", prose)
    return not (_OTHER_TARGET.search(rest) or _LOCATION.search(rest) or _EVIDENCE.search(rest))


def _observed_result(text: str) -> str:
    # In a compound question, an additional clause must ask for another
    # observation. A command or a request for callers keeps the original mode.
    for clause in re.split(r",? (?:and|or) (?=(?:what|which|how|who|where)\b)", text, flags=re.I):
        if re.search(r"\bfind\b", clause, re.I) or _TEST_READING.search(clause.rstrip("?") + "?"):
            continue
        if not re.match(
            r"(?:what|which) (?:[\w-]+ ){1,4}(?:(?:is|are|gets?) [\w-]+ed|"
            r"appears?|prints?|remains?|changes?|comes? back)\b",
            clause,
            re.I,
        ):
            return text
    # A collection can have a method named find. A value at a key
    # is also a result, even when the question uses the verb find.
    text = re.sub(
        r"\b((?:what|which) (?:\w+ ){0,3}(?:does|will|would)) find(?:\(\))? "
        r"(?=(?:return|yield|produce|emit)\?$)",
        r"\1 it ",
        text,
        flags=re.I,
    )
    text = re.sub(
        r"\b((?:what|which) (?:exact )?(?:value|slice|list|entry|object|string) "
        r"(?:do|will|would|can) (?:I|we)) find (?=(?:at|under|for) (?:the )?key \w+\?$)",
        r"\1 get ",
        text,
        flags=re.I,
    )
    if not _ASSERTION.search(text) and not re.search(
        r"\b(?:check\w*|verif\w*|validat\w*|expect\w*|cover\w*)\b", text, re.I
    ):
        text = _TEST_READING.sub("can I ", text)
    return text


def _runtime_request(prefix: str, text: str, *, observation: bool) -> str:
    # An introductory phrase can request references. Expand the caller
    # and handler cases only for a direct question or a runtime condition.
    condition = _RUNTIME_CONDITION.match(prefix)
    alternative = observation and _RUNTIME_CONDITION.match(
        re.sub(r"\binstead +", "", prefix, flags=re.I)
    )
    if prefix and (
        not (condition or alternative)
        or _LOOKUP.search(prefix)
        or _LOCATION.search(prefix)
        or _source_lookup(prefix)
    ):
        return text
    if alternative and not condition:
        return _observed_result(text)
    if condition:
        text = re.sub(
            r"^(?:which|what) handlers? responds?\b", "which handler runs", text, flags=re.I
        )
    if observation:
        text = _observed_result(text)
    # A parameter named path or test supplies an input. Keep prose, argument
    # values and any second request for evidence available to the lookup checks.
    text = re.sub(
        r"\b\w+\([^()\n]{1,512}\)",
        lambda call: re.sub(r"(?<=[(,])\s*\w+\s*=(?!=)", "option=", call[0]),
        text,
    )
    text = re.sub(
        r"\b(reach(?:es)?|to) (?:my|our) caller\b(?! of\b)", r"\1 the caller", text, flags=re.I
    )
    text = re.sub(
        r"\b((?:before|after|when|until) (?:I|we)) release (?=(?:a|the|my|our) \w+)",
        r"\1 unlock ",
        text,
        flags=re.I,
    )
    if not _ASSERTION.search(text) and not re.search(
        r"\b(?:check\w*|verif\w*|validat\w*|expect\w*|cover\w*)\b", text, re.I
    ):
        text = re.sub(
            r"\b(holds?|gets?|sees?|receives?|returns?|prints?|emits?|happens?|contains?) "
            r"(?:in|for|after) (?:(?:each|either) test|both tests)\s*\?$",
            r"\1 in each run?",
            text,
            flags=re.I,
        )
    # Keep the qualifier in "the waiting caller receives". It can name a test.
    return re.sub(
        r"\b((?:a|the) [\w-]+ )caller(?= (?:gets?|receives?|sees?|observes?)\b)",
        r"\1recipient",
        text,
        flags=re.I,
    )


def asks_for_behavior_source(query: str) -> bool:
    """Inputs can mention a test or a path. Only the requests decide the reply."""
    from server.code.app.search.command_reference import asks_for_command_producer, command_request

    if "```" in query or "~~~" in query or asks_for_command_producer(" ".join(query.split())):
        return False
    # A command's output location can be the result the caller needs.
    if command_request(query) is not None:
        return True
    prose = _QUALIFIED_CALL.sub("call(", _QUOTED_INPUT.sub("it", query.strip()))
    parts = re.split(r"(?<=[.?!;])\s+|\n+", prose)
    observation = _observation_only(prose, parts)
    behavior = False
    expanded = False
    extra = False
    # Setup can come before or after the request. Keep imperative and
    # abbreviated requests like "Point me to the tests." and "Tests please."
    for index, part in enumerate(parts):
        ask = _REQUEST.search(part)
        if not ask and _EXTRA_REQUEST.search(part):
            extra = True
        if not ask and not re.search(r"(?:\?|\bplease[.!]?)$", part, re.I):
            continue
        prefix = part[: ask.start()] if ask else ""
        request = part[len(prefix) :].lstrip(", ")
        # Keep the original interpretation if any follow-up remains.
        text = _runtime_request(
            prefix, request, observation=observation and index == len(parts) - 1
        )
        if text != request:
            # A conditional input may already have been recognized as such.
            # Only reconsider a request that would have returned locations.
            if _source_lookup(request):
                expanded = True
            else:
                text = request
        if _source_lookup(text) or re.match(
            r"including\s+(?:[\w-]+\s+){0,3}call sites?\b", prefix, re.I
        ):
            return False
        if ask and " " in text and (text.endswith("?") or ask.start() == 0):
            behavior |= asks_about_behavior(text) or bool(
                (_RESULT_QUESTION.match(text) or re.match(r"(?:how|is|are)\b", text, re.I))
                and _OBSERVATION.search(text)
            )
    # Only expand new cases when the caller hasn't also asked for evidence.
    # A link can otherwise be an input, such as a symbolic link in a directory.
    return behavior and not (expanded and (extra or _EVIDENCE.search(prose)))


def _call_context(query: str, units: list[CodeUnit], *, qualified: bool) -> bool:
    # Runner.compile() names the subject. Only the surrounding words
    # can turn that question into a request for tests or documentation.
    if qualified:
        query = _QUALIFIED_CALL.sub("(", query, 1)
    if _LOCATION.search(query) or re.search(
        r"\b(?:tested|specs?|specifications?|packages?|namespaces?|class(?:es)?)\b", query, re.I
    ):
        return False
    # Do not trade a test body or a leading test outline for implementation code.
    extra = [u for u in units if _noise_path(u.path, prose=True) or is_test_unit_path(u.path)]
    if any(u is units[0] or u.kind != "class_skeleton" for u in extra):
        return False
    if _implementation_request(query):
        return True
    # A pipeline can be the program under discussion.
    if not extra and _implementation_request(re.sub(r"\bpipeline\b", "", query, flags=re.I)):
        return True
    # "In my test" can supply inputs. It does not ask to write a test.
    questions = [s for s in re.split(r"(?<=[.?!])\s+", query) if "?" in s]
    if not questions or any(_TEST_CONTEXT.search(s) for s in questions):
        return False
    setup = re.sub(r"\b(?:in|during) (?:my|our|a|one|another|the) test\b", "", query, flags=re.I)
    return (
        qualified
        and setup != query
        and bool(re.search(r"\b(?:my|our|I|we)\b", query, re.I))
        and _implementation_request(setup)
    )


def _owns_call(
    query: str,
    unit: CodeUnit,
    parts: list[tuple[str, ...]],
    symbols: list[str],
    units: list[CodeUnit],
    *,
    verified: bool,
) -> bool:
    """A shared suffix does not make two modules or receivers interchangeable."""
    symbol = unnumbered(unit.symbol)
    name = bare_name(symbol)
    method = symbol.count("::") > 1 or (pathless(unit.path) and "::" in symbol)
    if not re.search(rf"(?:\.|::|->)\s*{re.escape(name)}\s*\(", query):
        return not method and not verified
    call = _QUALIFIED_CALL.search(query)
    if not call or call[1] != name or query[: call.start()].rstrip().endswith((".", "::", "->")):
        return False
    written = call[0].removesuffix("(").rstrip()
    path = tuple(re.split(r"::|\.", written))
    if path not in parts:
        return False
    if verified:
        return len(path) == 2
    # A package initializer or a module at the source root can have the
    # same import spelling as a longer raw symbol in another directory.
    suffix = "." + ".".join(path)
    if any(
        ("." + form).endswith(suffix)
        for other, candidate in zip(units, symbols, strict=True)
        if other is not unit and bare_name(candidate) == name
        for form in import_forms(other.path, candidate.split("::"))
    ):
        return False
    if tuple(re.split(r"::|\.", symbol))[-len(path) :] == path:
        return True
    # A Python package can expose a private implementation or add a
    # package prefix to a module at the source root.
    module = symbol.partition("::")[0].removeprefix("src.")
    package, _, leaf = module.rpartition(".")
    requested = ".".join(path[:-1])
    # A file header may have no symbol and a package can define its
    # exports directly in the initializer.
    sources = tuple("/" + p for p in def_paths_of_scope(requested))
    return (
        not method
        and unit.path.endswith(".py")
        and "::" not in written
        and len(path) >= 3
        and all(p.islower() for p in path[:-1])
        and (
            (len(path) == 3 and module == path[-2])
            or (leaf.startswith("_") and package == ".".join(path[:-2]))
        )
        and path[-2] not in {bare_name(s).casefold() for s in symbols}
        and not any(("." + s.partition("::")[0]).endswith("." + requested) for s in symbols)
        and not any(("/" + u.path).endswith(sources) for u in units)
    )


def _group_lookup(query: str, page: list[CodeUnit], ids: tuple[str, ...]) -> bool:
    # A method named Find or a string argument such as ["file"] can look
    # like a lookup. Keep any request outside those tokens intact.
    if not _LOOKUP.search(query):
        return False
    # A decorator in the setup of a hook question can itself be named define.
    if page and page[0].path.endswith(".py") and re.search(r"\b__\w+__\b", query):
        query = re.sub(r"(?<![\w.])@\w+\.\w+(?=\s*\()", "@decorator", query)
    for unit in page:
        if unit.unit_id in ids and unit.kind == "function":
            name = bare_name(unnumbered(unit.symbol))
            if _LOOKUP.fullmatch(name):
                query = re.sub(rf"\b\w+\.{re.escape(name)}\b", "it", query)
    prose = re.sub(r'(?<=[(,\[]) *"(?:\\.|[^"\\])*" *(?=[,\])])', " ", query)
    # A question about emitted output can ask for its destination too.
    prose = re.sub(
        r"\b(?:messages?|warnings?|errors?|output|text)\s+(?:\w+ ){0,3}"
        r"(?:appear|printed|displayed|shown|logged|emitted|sent),? and where(?=\s*\?)",
        "output",
        prose,
        flags=re.I,
    )
    return bool(_LOOKUP.search(prose))


_BLOCK_INPUT = re.compile(
    r"(?ms)^(?P<fence>```|~~~)[\w+#.-]*[ \t]*\r?\n(?P<code>.+?)\r?\n(?P=fence)[ \t]*\r?$"
)
_BOUND_VALUE = re.compile(
    r"(?m)^[ \t]*(?:(?:const|let|var|val)\s+)?(\w+)[ \t]*(?::=|=(?![=>]))[ \t]*\S"
)
_EXAMPLE_INPUT = re.compile(r"(?m)\b\w+[ \t]*\(|^[ \t]*\w+[ \t]*[:=]")
_FIELD_QUESTION = re.compile(r"(?i:\bwhat is) `(\w+)(?:\.\w+|\[\d+\])+`(?:, in order)?\?")
_CONTENTS = re.compile(
    r"\bwhat (?:is|are) (?:the )?(?:(?:exact|final) )?"
    r"(contents|elements|keys|entries|rows|slices|items|pairs) "
    r"(of|in|under|for) (?:(?:the|my|our) )?(\w+|`\w+`)"
    r"(?: and (\w+|`\w+`))?(?: afterwards?)?\?$",
    re.I,
)


def _example_names_path(prefix: str, example: str) -> bool:
    # A qualified package name can introduce the very call in the example.
    # Only exempt an unquoted name whose last component is that receiver.
    if "/" not in prefix and "\\" not in prefix:
        return False
    receivers = set(re.findall(r"`(\w+)\.\w+\s*\(", example))
    if receivers:
        prefix = re.sub(
            r"(?i:\b(?:using|use|with)) (?:[\w.-]+/)+(\w+)(?=[,’'.]| with\b|$)",
            lambda m: "package" if m[1] in receivers else m[0],
            prefix,
        )
    return "/" in prefix or "\\" in prefix


def _collection_inputs(inputs: str) -> set[str]:
    """Plain contents are ambiguous. Require a collection operation on the target."""
    names: set[str] = set()
    for call in re.finditer(
        r"\b(?:(\w+)\.)?(?:add|append|clear|delete|discard|extend|insert|merge|normalize|"
        r"pop|push|put|remove|reset|reverse|set|sort|store|update)\s*\(([^()]*)\)",
        inputs,
        re.I,
    ):
        if call[1]:
            names.add(call[1])
        else:
            names.update(re.findall(r"\b\w+\b", call[2]))
    return names


def _collection_result(query: str) -> str:
    """A question about container contents needs an operation and a point in time."""
    from server.code.app.search.script_evidence import _NON_CODE
    from server.code.domain.extract.lang_text import _TEXT_BASENAMES
    from server.code.domain.facets import extract_code_facets

    query = query.rstrip()
    if not (request := _CONTENTS.search(query)):
        return ""
    # The source object in a copy operation describes input data.
    example = re.sub(
        r"\bsource (struct|list|object|map|array|slice) (has|contains|holds)\b",
        r"input \1 \2",
        query[: request.start()],
        flags=re.I,
    )
    # Mask calls and initializers, keeping quoted prose and targets visible.
    prefix = _QUOTED_INPUT.sub(
        lambda m: "value" if m[0].startswith("`") and re.search(r"[(){}=]", m[0]) else m[0][1:-1],
        example,
    )
    subject = request[0].replace("`", "")
    # Asking for the contents of an arbitrary noun need not refer to the
    # operation. Require a named input or the fields of a supplied record.
    targets = {s.strip("`") for s in request.groups()[2:] if s}
    snippets = [
        _NON_CODE.sub(" ", quote[0][1:-1]).partition("#")[0]
        for quote in _QUOTED_INPUT.finditer(example)
        if quote[0].startswith("`")
    ]
    if not any(re.search(r"\b\w+\s*\(.*\)", code) for code in snippets):
        return ""
    # An arbitrary noun in the setup need not name the affected value.
    inputs = " ".join(s for s in snippets if re.search(r"[(){}=]", s))
    variables = _collection_inputs(inputs)
    if request[1].casefold() != "contents":
        variables.update(name for code in snippets for name in _BOUND_VALUE.findall(code))
    prose = _QUOTED_INPUT.sub(" ", example)
    variables.update(re.findall(r"\bwith (data|items|values|rows|entries)\b", prose))
    if re.search(r"\bfields\b", prose, re.I):
        variables.update(
            re.findall(r"\b(\w+)\s+(?=\[\]|\*?(?:string|bool|u?int\d*|float\d+|byte)\b)", prose)
        )
        if (
            request[1].casefold() == "slices"
            and request[2].casefold() == "under"
            and len(targets) == 2
            and re.search(r"\bstruct\b", prose, re.I)
        ):
            variables.update(targets)
    if not targets <= variables:
        return ""
    if (
        query_names_file(query)
        or extract_code_facets(query)[0]
        or _example_names_path(prefix, example)
        or _EVIDENCE.search(prefix.replace("-", " "))
        or _EVIDENCE.search(inputs)
        or re.search(
            r"\b(?:call|dependency|reference|import)[ -](?:graph|tree|chain|hierarchy)s?\b"
            r"|\b(?:need|want|would like|require|give|show|include|find|trace|locate|"
            r"provide|enumerate)\b",
            prose,
            re.I,
        )
        or re.search(
            r"\b(?:\w+[- ]sites?|refs?|listed|shown|located|visible|usages?|uses? of|"
            r"occurrences?|matches? of|calls? to|invocations?|"
            r"(?:its|their|all) (?:uses|invocations|callers))\b",
            prefix,
            re.I,
        )
        or re.search(
            r"\b(?:sub[- ]?)?(?:dirs?|director(?:y|ies)|folders?)\b", prefix + subject, re.I
        )
        # An argument to a constructor can itself name a path.
        or any("/" in m[0] or "\\" in m[0] for m in _QUOTED_INPUT.finditer(example))
        or re.search(
            r"\b(?:path|mkdirs?|makedirs|rmdir|readdir|listdir|scandir|opendir|glob|"
            r"copytree|rmtree|extractall)\s*\(",
            inputs,
            re.I,
        )
        or _source_lookup(prefix)
        or _source_lookup(subject)
        or any(
            word in _TEXT_BASENAMES or word in {"pipfile", "repo", "repository"}
            for word in re.findall(r"\w+", (prefix + subject).casefold())
        )
    ):
        return ""
    setup = _QUOTED_INPUT.sub("it", example)
    # Each sentence should describe the example. An independent request
    # can otherwise disappear when its quoted call becomes a pronoun.
    if any(
        not re.match(
            r"(?i)^(?:in [\w+#.-]+,? )?(?:(?:I|we) (?:use|run|call|have|create|make|set|"
            r"try|invoke|pass|start|assign|define|build|construct|execute|send)\b|"
            r"after it\b|(?:the|my|our) .{0,120}\bfields?\b)",
            part.strip(),
        )
        for part in re.split(r"(?<=[.!?;])\s+|\n+", setup)
        if part.strip()
    ):
        return ""
    if _LOCATION.search(prefix) or any(
        _REQUEST.match(s)
        or re.match(
            r"(?i)(?:(?:please|also|then) +)*(?:return|(?:I|we) (?:need|want|would like))\b", s
        )
        for s in re.split(r"(?<=[.?!;,])\s+|\s+(?:and|then|also)\s+|\n+", prefix, flags=re.I)
    ):
        return ""
    if "?" in setup or not (
        re.search(r"\bafter it,?\s*$", setup, re.I) or re.search(r"\bafterwards?\?$", query, re.I)
    ):
        return ""
    # Only change the observation word. A request for the contents of
    # a module or directory still needs the ordinary lookup checks.
    return setup + query[request.start() : request.start(1)] + "values" + query[request.end(1) :]


_OUTPUT_FORMAT = re.compile(
    r"(?:please )?(?:(?:preserve|show|keep) (?:the )?(?:white ?space|spacing|spaces|indentation)|"
    r"(?:for (?:any|each) (?:nested )?(?:error )?(?:map|object|record|item),? )?"
    r"(?:give|list|show) (?:(?:just|only) )?(?:(?:the|its) )?(?:keys|fields|values))[.!]?",
    re.I,
)
_INLINE_CALL = re.compile(r"`(?:new )?(?:\w+(?:\.|::))*\w+\([^;`]*\)`")


def _example_word(match: re.Match[str]) -> str:
    from server.code.app.search.preview import _OTHER_INTENT

    # A quoted result key is data. Keep ordinary names such as a test or
    # a guide visible to the checks for other requests.
    if match.string[: match.start()].lower().endswith((" under ", " at ")):
        return "it"
    name = match[0][1:-1]
    if _OTHER_INTENT.search(name.partition("(")[0]):
        return name
    if _INLINE_CALL.fullmatch(match[0]):
        return "call()"
    return name if re.fullmatch(r"[\w ./-]+", name) else "it"


def _example_result(query: str) -> bool:
    """A quoted call can supply a value even when the same words can ask for callers."""
    from server.code.app.search.preview import _OTHER_INTENT

    if "```" in query or "~~~" in query or query_names_file(query):
        return False
    question, mark, tail = " ".join(query.split()).rpartition("?")
    if not mark or (tail and not _OUTPUT_FORMAT.fullmatch(tail.strip())):
        return False
    if not any(_INLINE_CALL.fullmatch(m[0]) for m in _QUOTED_INPUT.finditer(question)):
        return False
    prose = _QUOTED_INPUT.sub(_example_word, question)
    # Only reconsider a single request. One question mark can end two questions.
    requests = re.split(r"\b(?:what|which|how|who|where|why)\b", prose, flags=re.I)
    if len(requests) != 2:
        return False
    setup = requests[0]
    if "?" in prose or any(
        not re.match(r"(?:I|we|the|my|our|in|for|with|using|given|when|after|if)\b", part, re.I)
        for part in re.split(r"(?<=[.!;])\s+", setup.strip())
        if part
    ):
        return False
    # Keep "which calls to X return a value?" as a request for locations.
    result = re.sub(
        r"\b((?:what|which) (?:[\w-]+ ){0,3}(?:does|do|will|would) "
        r"(?:[\w-]+ ){0,3}calls?) to call\(\) (?=(?:return|yield|produce|emit)\b)",
        r"\1 ",
        prose,
        flags=re.I,
    )
    result = re.sub(
        r"\b((?:map|dictionary|object|result|record) returned by call\(\), )"
        r"what(?:, if anything,)? is (?=(?:under|at)\b)",
        r"\1what value is ",
        result,
        flags=re.I,
    )
    if re.search(
        r"\bwhat (?:[\w-]+ ){0,3}(?:text|output|bytes) (?:does|will|would) it write\b", result, re.I
    ):
        result = re.sub(r"\bin a separate document\b", "in a separate output", result, flags=re.I)
    if (
        (result == prose and not tail)
        or _OTHER_INTENT.search(result)
        or _OTHER_TARGET.search(result)
        or _LOCATION.search(result)
        or _LOOKUP.search(result)
        or _EVIDENCE.search(result)
        or re.search(r"\b(?:refs?|call graph|do not|don['’]t|no source)\b", result, re.I)
        or not _implementation_request(result)
    ):
        return False
    return asks_for_behavior_source(result.replace("call()", "it") + "?")


def asks_for_coding_source(query: str) -> bool:
    """A coding client can ask for the value of a field in a supplied example."""
    if ".unwrap()" in query and len(query) <= 2048:
        from server.code.app.search.rust_iteration_question import (
            asks_for_iterator_locations,
            iterator_request,
        )

        example = " ".join(query.split())
        if asks_for_iterator_locations(example):
            return False
        if iterator_request(example):
            return True
    if asks_for_behavior_source(query):
        return True
    from server.code.app.search.preview_delegation import MAX_BODY_CHARS

    if ("`" not in query and "~~~" not in query) or len(query) > MAX_BODY_CHARS:
        return False
    if _example_result(query):
        return True
    if not query.rstrip().endswith("?"):
        return False
    outside = query
    block = _BLOCK_INPUT.search(query)
    if block:
        setup, request = query[: block.start()], query[block.end() :]
        # A pasted issue or a question inside a block is not the user's request.
        if (
            "?" in setup
            or not _EXAMPLE_INPUT.search(block["code"])
            or not re.search(r"\b(?:I|we)\b", setup, re.I)
            or not re.search(r"\b(?:run|call|use|try|load|execute|pass|send|read)\b", setup, re.I)
            or not request.strip()
        ):
            return False
        outside = setup + "\n" + request
    if any(m in outside or (block and m in block["code"]) for m in ("```", "~~~")):
        return False
    prose = _QUOTED_INPUT.sub("it", outside)
    collection = "" if block else _collection_result(outside)
    if collection:
        prose = collection
    if (
        _LOOKUP.search(prose)
        or _EVIDENCE.search(prose)
        or _TEST_REQUEST.search(prose)
        or any(_EXTRA_REQUEST.search(p) for p in re.split(r"(?<=[.?!;])\s+|\n+", prose))
        or not _implementation_request(prose)
    ):
        return False

    if collection:
        return asks_for_behavior_source(collection)
    snippets = re.findall(r"`([^`\n]+)`", outside)
    if block:
        snippets.append(block["code"])
    names = {n for code in snippets for n in _BOUND_VALUE.findall(_QUOTED_INPUT.sub("it", code))}
    # Standalone field names can be definition lookups. Only supply this
    # signal for a local that the example actually assigns.
    request = _FIELD_QUESTION.sub(
        lambda m: "What value results?" if m[1] in names else m[0], outside
    )
    return (block is not None or request != query) and asks_for_behavior_source(request)


def group_subject(query: str, page: list[CodeUnit], ids: tuple[str, ...]) -> bool:
    """A caller question needs the wrapper even when its callees form a complete chain."""
    query = " ".join(query.split())
    if (
        _OTHER_SUBJECT.search(query)
        or _asks_for_its_callers(query)
        or _TEST_REQUEST.search(query)
        or _ASSERTION.search(query)
        or _group_lookup(query, page, ids)
    ):
        return False
    # A setup statement may identify the user's inputs. Keep other functions
    # named in the actual request ahead of the group.
    requests = [s for s in re.split(r"(?<=[.?!])\s+", query) if s.endswith("?")]
    request = " ".join(requests) if requests else query
    mentioned = set(_LEAF.findall(request))
    for unit in page:
        if unit.kind != "function":
            continue
        name = bare_name(unnumbered(unit.symbol))
        if unit.unit_id in ids:
            if name and (asks_for_named_callers(query, name) or asks_for_wrapper(query, name)):
                return False
        elif name in mentioned:
            # A Java constructor shares the receiver's name. Naming a type
            # in a comparison does not itself request construction.
            if (
                unit.path.endswith(".java")
                and unnumbered(unit.symbol).rpartition("::")[2] == f"{name}.{name}"
                and not re.search(
                    rf"\b{re.escape(name)}\s*(?:<[^();?]*>\s*)?\(|\bconstructors?\b",
                    request,
                    re.I,
                )
            ):
                continue
            return False
    return True


def called_body(
    query: str,
    units: list[CodeUnit],
    *,
    page_size: int | None = None,
    verified_export: str = "",
) -> int | None:
    """Keep the one called function on a tight page, with its actual owner visible."""
    if "```" in query or "~~~" in query:
        return None
    # The search memo treats whitespace variants of the same prose as one request.
    query = " ".join(query.split())
    page = units[:page_size]
    if (
        len(page) < 2
        or "(" not in query
        or not (asks_about_behavior(query) or _RESULT_QUESTION.search(query.rpartition("?")[0]))
        or _LOOKUP.search(query)
        or _OTHER_SUBJECT.search(query)
        or _TEST_REQUEST.search(query)
        or _ASSERTION.search(query)
        or re.search(r"\bconstructor\b", query, re.I)
        or query_names_file(query)
        or any(u.namespace for u in page)
    ):
        return None
    parts, _ = spelled_names(query, _MAX_CONTEXT_UNITS + 1)
    if len(parts) > _MAX_CONTEXT_UNITS:
        return None
    # A stronger owner later in the ranking can rule out a re-export on this page.
    symbols = [unnumbered(u.symbol) for u in units]
    if verified_export:
        # The package binding settles ownership, not the subject of the question.
        matches = [i for i, u in enumerate(page) if u.unit_id == verified_export]
        if len(matches) != 1:
            return None
        index, qualified = matches[0], True
    else:
        targets = named_targets(query, symbols)
        matches = [
            i
            for i, symbol in enumerate(symbols)
            if (owners := targets.get(bare_name(symbol))) is not None
            and (not owners or symbol in owners)
        ]
        if len(matches) != 1:
            return None
        index = matches[0]
        qualified = bool(targets[bare_name(symbols[index])])
    if not 0 < index < len(page):
        return None
    unit = units[index]
    name = bare_name(symbols[index])
    if any(len(p) > 1 and p[-1] != name for p in parts):
        return None
    # Even a plain word can identify a competing result, as in
    # "What does the build function do before calling parse(x)?"
    leaves = set(_LEAF.findall(query)) - {name}
    if not leaves.isdisjoint(map(bare_name, symbols[: len(page)])):
        return None
    if (
        unit.kind != "function"
        or not unit.body
        or called_names(query) != {name}
        or not _owns_call(query, unit, parts, symbols, units, verified=bool(verified_export))
        # A name can occur in its own qualifier, as in parse.parse().
        or len(re.findall(rf"\b{re.escape(name)}\b(?!\s*(?:\.|::|->)\s*\w)", query)) != 1
        or unit.body.startswith(continuation_prefixes())
        or unit.elided
        or unit.granularity != "unit"
        or _noise_path(unit.path, prose=True)
        or is_test_unit_path(unit.path)
        or _asks_for_its_callers(query)
        or asks_for_named_callers(query, name)
        or asks_for_wrapper(query, name)
    ):
        return None
    return index if _call_context(query, page, qualified=qualified) else None


def named_function(symbols: list[str], query: str) -> int | None:
    # A selector after a parenthesized Go pointer type can name another
    # target, e.g. (*Queue).Reset(q). The name scanner skips that selector.
    if re.search(r"\(\s*\*\s*(?:\w+\.)?\w+\s*\)\s*\.", query):
        return None
    question, tested = query, ""
    if not asks_for_implementation(query):
        if not (scenario := _test_scenario(query)):
            return None
        question, tested = scenario
    if not asks_about_behavior(question) and (
        not _RESULT_QUESTION.search(question.rpartition("?")[0]) or _LOOKUP.search(question)
    ):
        return None
    names = named_targets(
        query, symbols, require_all_within=settings.code_search_places_query_max_words
    )
    matches = [
        i
        for i, symbol in enumerate(symbols)
        if (owners := names.get(bare_name(symbol))) is not None and (not owners or symbol in owners)
    ]
    if len(matches) != 1:
        return None
    name = bare_name(symbols[matches[0]])
    if tested and (tested != name or not names[name]):
        return None
    # "My client calls f. What will it return?" describes the inputs.
    requests = [
        s
        for s in re.split(r"(?<=[.?!])\s+", question.strip())
        if s.endswith("?") or _LOOKUP.search(s)
    ]
    for request in requests or [query]:
        if asks_for_named_callers(request, name):
            return None
        # In "When does f use it?" the pronoun can refer to an input.
        if not re.search(rf"\b{re.escape(name)}\b", request) and _asks_for_its_callers(request):
            return None
    return matches[0]
