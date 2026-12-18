# Links

A link is an item's statement that it names another item: an issue a change closes, a
commit a page cites, a ticket a thread mentions. This page covers reference rules, the
patterns that find such references in stored text: how a rule is written, how it
compiles, the order a match runs in, what each drop reason means, why a scan is linear
in the text, and the rules Loom ships.

Reference rules are pure code with no I/O and no settings: a caller hands
`server/knowledge/domain/reference_rules.py` a rule and a text and reads the matches.
No sync or op runs them, so no link is stored from them.

## Reference rules

A reference rule is data, a `ReferenceRule`, so a deployment adds the forms its own
text uses without a code change, and the code holds no host, template or organisation
name (`tests/unit/test_extraction_literals.py`).

| Field            | Holds                                                                                                                                                                |
| ---------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `id`, `version`  | The rule's name (lower case, at most 48 characters) and its version                                                                                                  |
| `pattern`        | An RE2 pattern of at most 1,000 characters, with named groups for the values the address needs                                                                       |
| `case_sensitive` | Whether the pattern and its negative patterns match case; default `true`                                                                                             |
| `applies_to`     | The item kinds, fields (`title`, `body`), sections and authors the rule reads; the caller applies it                                                                 |
| `address`        | `template` with `{field}` placeholders (at most 512 characters), `context` (`container` or `none`) and `lower`, the fields lower-cased before the template is filled |
| `validators`     | Up to 8 checks of one capture each: `known_set`, `range` or `checksum` (`luhn`, `mod97`, `mod11`)                                                                    |
| `exclusions`     | `fenced_code`, `html_comments`, `quotes`, `negation_window`, `negative_patterns` and `line_start`                                                                    |
| `output`         | Up to 4 outputs: `link` (a relation), `mention` (an entity kind and a capture) or `key` (a key kind and a capture)                                                   |

Alternatives that capture one field name their groups `name`, `name_1` … `name_9`; the
first non-empty one fills `{name}`. With `context: container`, a placeholder the match
leaves empty takes the item's own container field (its owner and repository, for
example), and the match is bare.

### Compile

`compile(rule, context_fields=...)` builds the rule's RE2 programs and checks its
template. Every refusal is a `ValidationError` (422) whose `detail.reason` says why and
whose `detail.field` names the rule's part:

| `reason`            | When                                                                                                                                                                                                                                                                                                                                                             |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `pattern_invalid`   | RE2 refuses the pattern (a backreference, lookaround or a syntax error), the pattern holds `\C` or a lone surrogate, a group name opens two groups, the pattern matches empty text, or a negative pattern names a group, which nothing fills. A refusal that names a fragment sets `refused` to it and `position` to where it first stands in the rule's pattern |
| `pattern_too_large` | The pattern, the negation window's terms, a negative pattern or the negative patterns together compile to more than 4,096 RE2 instructions, or past RE2's 8 MiB memory bound. Split the rule in two, use fewer or shorter negation terms, or shorten or drop a negative pattern                                                                                  |
| `template_field`    | The template has surrounding blanks, a control character or an unmatched brace, a placeholder is not a field name or is neither a group nor a container field, a `lower` entry is not a placeholder, or a validator or output capture is neither a group nor a placeholder                                                                                       |

The rule's own pattern compiles first, so a refusal is RE2's over the rule's text. With
`line_start`, the pattern is then wrapped so the reference starts its line, after blanks
or a list bullet. RE2 reads a `\Q` that no `\E` closes as text to the pattern's end, so
such a pattern gets its `\E` before it is wrapped, or joined with the rule's other
negative patterns, and means what it meant alone. A pattern that matches empty text
anywhere, such as `x*` or `\b`, is refused: an empty match names nothing, and one at
every position would spend the item's scan budget. RE2's `\C` matches one byte of a
character's UTF-8, so a match could split a character; it is refused in every pattern a
rule holds, and `.` matches one character.

`compile_pattern` is the one entry for any other RE2 pattern a source profile carries,
and holds it to the same bounds: RE2's memory bound, 4,096 instructions and no `\C`.
`compiled_json` caches compiled rules by their canonical JSON (`canonical_json`), and
the 16-hex `digest` names that JSON. The canonical JSON leaves out every field at its
default, so a field a later build adds with a default changes no stored rule's digest,
and builds N-1 and N digest a rule alike. The cache holds at most 64 rules, and RE2
keeps each of the four programs a rule searches within its 8 MiB memory bound, so the
cache holds at most 2 GiB.

### Match order

`prepare(text)` reads a text once for every rule of its item, and encodes it to UTF-8
once for every rule's search. A lone surrogate, which JSON can carry and UTF-8 cannot
hold, reads as `?`, so every offset stays the text's own.
`match(compiled, prepared, context, budget)` then takes each candidate in text order:

1. The candidate spends one of the item's scan budget. With none left, the scan stops
   and the result is `saturated`.
2. A candidate longer than 2,048 characters is dropped `too_long` before its groups are
   read.
3. Exclusions apply where the reference starts: at the candidate's start, or with
   `line_start` past the blanks and bullet before it, which the candidate's groups give.
   The first that applies wins: past the bound of a scan of a structure the rule
   excludes (`excluded_saturated`), in fenced or inline code (`excluded_code`), in an HTML
   comment (`excluded_comment`), on a line starting with `>` (`excluded_quote`), a
   negation term in the window before the reference (`excluded_negation`), or a negative
   pattern on the reference's line, at most 200 characters each side (`excluded_pattern`).
4. Its groups are read over the candidate alone, with the whole text as context, so
   `^`, `$` and `\b` at its ends hold as they did in the whole text.
5. Each placeholder takes its capture, else the item's container field; one with
   neither drops the match as `unknown_container`. The `lower` fields are lower-cased,
   and the validators and outputs read each template field as the address holds it.
6. Validators run in order and the first failure wins: a value outside the known set or
   failing its checksum is `invalid`; a `range` value that is not a number or below `min`
   is `invalid`, and one above the container's highest known number plus `margin` is
   `out_of_range`. A mention or key whose capture the match left empty names nothing,
   and is `invalid` too.
7. The template is filled. A value holding a blank, a control character or a brace, or
   an address past 2,048 characters, is `template_invalid`.
8. The outputs are built; a mention's or key's value is its capture, casefolded.
9. A match whose address and outputs repeat an earlier one counts `repeated`. Past the
   item's limit of distinct matches, a new one is `capped`.

A `range` check abstains, counted `range_unchecked`, unless the reference names the
item's own container and the caller knows that container's highest number: Loom cannot
know another container's numbers, and refusing them would drop every cross-container
reference.

The negation window ends at the reference and starts at its line or `window_chars`
back (24 by default). A term matches as a whole word, so `cannot` and `notably` hold no
`not`, also where the window starts inside the word, and neither does `notABC-1`, where
the reference starts inside it. A negative pattern is searched as in the whole text:
where its reach cuts a line, `^`, `$` and `\b` see the characters past the cut, and `^`
matches at a line start only under `(?m)`.

### Drop reasons

| Counter              | Meaning                                                                            | Counts as a drop |
| -------------------- | ---------------------------------------------------------------------------------- | ---------------- |
| `matched`            | A distinct accepted match                                                          | no               |
| `repeated`           | A repeat of an accepted match                                                      | no               |
| `range_unchecked`    | An accepted match whose range check abstained                                      | no               |
| `excluded_*`         | Text the rule is set to skip: code, comments, quotes, negations, negative patterns | no               |
| `excluded_saturated` | Text past the point a scan of a structure the rule excludes stopped at its bound   | no               |
| `too_long`           | A candidate longer than 2,048 characters                                           | yes              |
| `invalid`            | A validator refused the value, or a mention's or key's capture is empty            | yes              |
| `out_of_range`       | A number above the container's highest known number plus the margin                | yes              |
| `unknown_container`  | A placeholder with no capture and no container field                               | yes              |
| `template_invalid`   | A value the address cannot hold, or an address past the bound                      | yes              |
| `capped`             | A distinct match past the item's limit                                             | yes              |

`MatchResult.dropped` sums the drops; `sample` keeps the first 20 candidates that were
not accepted, for a preview.

### Structure scans

`prepare` reads each structure on first use and keeps it for every rule of the item.
Code and HTML comments are read in one pass, whichever opens first, as
`server/code/domain/markdown_code.py` reads them: a fence or a backtick inside a comment
hides nothing, and a `<!--` inside code opens no comment. Fences are read as CommonMark
reads them, which `markdown_code` does more loosely: it takes a fence at any indent and
a closing fence with text after it, so in ` ```\nFixes #1\n``` x\nFixes #2 ` it
hides only `#1`, where reference rules hide both. The CommonMark reading is the one reference
rules keep.

- Fenced blocks: a fence of three or more backticks or tildes opens a block, and a line
  of the same character, at least as long, with nothing after it, closes it
  (`server/knowledge/domain/section_split.py`). A backtick fence with a backtick after
  it on its line opens none: ` ```a``` b ` holds a code span. An unclosed fence runs to
  the end of the text.
- Inline code: a backtick span on one line.
- HTML comments: from a `<!--` to what ends it, as HTML ends it
  (`server/core/html_comments.py`). A `<!--` that nothing ends hides nothing, as for
  every Loom reader of such text.
- Quotes: lines starting with `>`.
- Sections (`section_spans`): an ATX heading's body runs to the next heading of the same
  or a higher level, an empty one such as `##` included, though it names no section. A
  heading inside a fenced block is none, and a closing `#` run counts only after a
  blank, so `## Using C#` is the section `Using C#`. The caller
  passes a section's span as the match context's `within`.

The code and comment pass and the quote scan each read at most 10,000 matches. Past
that point the structure is unknown: a candidate there of a rule that excludes that
structure (`fenced_code` or `html_comments` for the pass, `quotes` for the scan) is
`excluded_saturated`, and a rule that excludes neither reads on. Code and comments share
the bound because each decides where the other opens.

### Linear time

RE2 runs in time linear in the input for any pattern, so no rule can backtrack. The
constant depends on the pattern. RE2 searches with a DFA it builds as it reads, within
the pattern's 8 MiB memory bound, at a few steps per character. Where the DFA outgrows
that bound, RE2 falls back to its NFA, which reads up to the whole program at each
character: still linear, but slower by up to the program's size. Counted repetitions
of one class in a row (`[a-z]{1,600}[a-z]{1,600}` over a run of letters) do this and
take seconds on 1 MiB. A pattern whose DFA needs a state for each run of the last 21
characters (`a[ab]{20}X` over random `a` and `b`) does it too, at a cost its short
program keeps under a second. These bounds keep the constant small:

- A rule's pattern, its negation window, each of its negative patterns and their
  alternation compile to at most 4,096 instructions, which bounds the NFA's cost per
  character. The negation window's two word-boundary classes take about 2,700 of them,
  which leaves its terms about 1,400.
- Candidates are found by the pattern with its groups made non-capturing, which RE2
  runs by its DFA alone; a capturing group would make it read the whole match again.
- Groups are read only over a candidate of at most 2,048 characters, at a cost of the
  candidate's length times the program.
- Each item has a scan budget of `max(2 × limit, 2,000)` candidates
  (`Budget.for_item`), shared by its rules; every window search reads a bounded slice,
  so a text of one long line costs no more.

`tests/unit/test_reference_rules_linear.py` runs every shipped rule, every profile
sample's rules, four backtracking-prone patterns, counted repetition near the program
bound, `a[ab]{20}` (which matches random `a` and `b` every 22 characters or so, so the
scan budget stops it) and a rule whose 16 negative patterns and negation window sit at
their bounds over 1 MiB adversarial inputs, and each pair finishes within 100 ms of CPU
time on the machine the bound was set on. A slower or loaded runner scales the bound by
its own time for a fixed scan written without reference rules, so the check judges the
rule, not the runner. That bound is measured for those rules: a rule whose DFA falls
back, as above, takes longer, and the test checks that `a[ab]{20}X` grows linearly with
its input.

`match` bounds the candidates a scan reads, not its time, and each RE2 search is one
native call that Python cannot interrupt: a thread left running past a timeout keeps
spending CPU. A consumer that runs rules it does not ship over many items must bound
each item's scan in one of two ways: run the scans in a separate process it kills at
the bound, or cap the text a scan reads (a rule within every compile bound took about
14 s per MiB, so a bound of 100 ms admits about 7 KiB of such text). It treats a scan
stopped at the bound, or the text past the cap, as `saturated`: the references past
that point are unknown, not absent, so it removes no link the item held.

### Shipped rules

Loom's defaults ship as data in `server/knowledge/domain/reference_rules_defaults.json`,
loaded by `default_rules()` and `default_rule(id)` through the same model:

| Rule                 | Matches                                                                                             | Address                                   | Relation     |
| -------------------- | --------------------------------------------------------------------------------------------------- | ----------------------------------------- | ------------ |
| `closing_references` | `closes`, `fixes` or `resolves` and an issue (`#12`, `owner/repo#12` or its URL), starting its line | `github://{owner}/{repo}/issues/{number}` | `fixes`      |
| `url_references`     | An issue URL                                                                                        | `github://{owner}/{repo}/issues/{number}` | `references` |
| `commit_references`  | A full 40-character commit hash, bare, as `owner/repo@hash` or as its URL                           | `github://{owner}/{repo}/commit/{sha}`    | `references` |

`closing_references` skips code, HTML comments and quotes, and its negation window
holds `not`, `never`, `no longer` and the negative contractions, so `does not close #12`
links nothing even in a copy of the rule without line anchoring. `fixture #12` names no
keyword. A short commit hash names no stored address, so only full hashes match.

## Source entry points

- `server/knowledge/domain/reference_rules.py`: `ReferenceRule` and its parts,
  `compile`, `compile_pattern`, `compiled_json`, `canonical_json`, `prepare`,
  `code_spans`, `comment_spans`, `quote_spans`, `section_spans`, `match`,
  `MatchContext`, `Budget`, `MatchResult`, `REASONS`, `DROPS`, `default_rules`,
  `default_rule`.
- `server/knowledge/domain/reference_rules_defaults.json`: the shipped rules.
- `server/core/caller_regex.py` (`compile_caller_regex`): RE2, whose refusal carries
  the fragment RE2 names, and where it first stands in the pattern, when RE2 names one.
- `server/core/digit_checks.py`: the Luhn, MOD 97-10 and MOD 11 checks the `checksum`
  validator runs.

## Invariants

- A rule compiles to RE2 or is refused; no construct is emulated.
- Every candidate the scan reads is accepted, counted as a repeat, or counted under one
  reason.
- A rule that excludes a structure takes no link from text past the bound of that
  structure's scan.
- A rule's code holds no host, template or organisation name; those are data.

## Related

- [Document sources](document-sources.md)
- [Source contract](source-contract.md)
