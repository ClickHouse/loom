# Code tools for model integrations

An indexed code namespace and a token with read access let an SDK tool loop investigate
definitions, behavior and relationships with `loom_code_lookup`. Enable it explicitly on
`AgentTools`; the memory tools keep their own namespace. The model chooses whether to call
the tool. Availability and guidance do not guarantee adoption or a performance gain.

```python
tools = bot.tools(
    code_namespace="code-repo",
    only=["loom_code_lookup"],
    max_result_chars=12_000,
)
definitions = tools.definitions("anthropic")
# Give definitions to the model; dispatch its selected name and arguments:
result = await tools.execute("loom_code_lookup", {"kind": "symbol", "target": "pkg.Reader.read"})
```

```ts
const tools = bot.tools(
  { userId: "u1", sessionId: "thread-42" },
  { codeNamespace: "code-repo", only: ["loom_code_lookup"], maxResultChars: 12000 },
);
const definitions = tools.definitions("openai");
const result = await tools.execute("loom_code_lookup", {
  kind: "callers",
  target: "pkg.Reader.read",
  depth: 2,
});
```

Omit `only` to offer the code lookup first, followed by the default memory tools. Without
a code namespace, the default memory tools and their order are unchanged. Explicitly
selecting `loom_code_lookup` without its namespace fails at construction. Generic,
Anthropic and OpenAI definitions use the existing provider formats; no model dependency
is required.

## Choose evidence by intent

Use indexed investigation first for definitions, behavior, callers and prospective
impact, including bug reports that quote an identifier or error. A quoted name does not
make a bug report a literal-search task. Use local tools for an explicit literal-search
request, uncommitted or unindexed files, or insufficient or abstaining results. Reuse
sufficient evidence already supplied. Unrelated work needs no code lookup.

| `kind`    | `target`                                               | Request                                                           |
| --------- | ------------------------------------------------------ | ----------------------------------------------------------------- |
| `symbol`  | Named definition, preferably qualified, or `path:line` | Include the body. Omit history, examples and uses.                |
| `search`  | Natural-language question about behavior               | `top_k=3` for ordinary search, `top_k=8` for Python file previews |
| `callers` | Symbol reference or `path:line`                        | `depth` 1–3, default 1, at most 20 edges across all hops          |
| `impact`  | Symbol reference or `path:line`                        | `depth` 1–2, default 2, at most 20 impacted symbols per hop       |

Both SDKs disable lessons and omit `token_budget`. By default, neither
`code.symbol` nor `code.search` caps estimated tokens. The server can set
a search budget with `LOOM_CODE_SEARCH_TOKEN_BUDGET`. The
[client character limit](#read-bounded-results) applies after the server replies.

Named lookups accept compact references such as `pkg.Reader.read`,
`src.pkg::Reader::read`, `DB::Context::getSettingsRef`, `std::vector<int>::push_back`,
`Foo::~Foo`, `Foo::operator()` and `src/Foo.cpp:123`. Use a path and line when a signature
needs whitespace. Prose is rejected before these reference-only operations; use `search`
for conceptual questions. `depth` is rejected for `symbol` and `search`.

The application fixes the organization and code namespace. The model may send only
`kind`, `target` and optional `depth`; extra fields, including tenant scope, wire operation
and budgets, are rejected before a request. Authorization errors propagate without
retrying a different scope. Memory tools still address the Agent's memory namespace.

## Resolve one location question from a host

A host that only needs locations can call the plugin directly before it
starts a model turn. Set `PLUGIN` to the installed plugin directory. Run
from the indexed checkout with the code plane enabled and the plugin's
usual server and token. This command is opt-in.

```sh
printf '%s\n' 'Which files define the functions on the call chain from run_queue to choose_job?' |
  node "$PLUGIN/bin/loom-code-locate.mjs" --stdin
```

The command reads one UTF-8 line of at most 4096 bytes including the
newline. It also recognizes questions like these.

- Which files define the direct caller of choose_job, choose_job itself, and the handler it selects?
- A traceback says line 4 raised ValueError("bad width"). It came from either store_copy or run_queue. Which single file matches that physical line number, counting blank lines from the top of the file?

It sends symbol names and lookup options to the server. The question,
exception message and line number stay local. It checks the indexed
revision against HEAD and declines tracked edits. Untracked files are
outside the search. For a traceback it checks both numbered excerpts
against tracked files of at most 1 MiB each. It declines uncertain
definition boundaries and complex quoting above a definition.

Read the JSON object on stdout. Exit 0 (`found`) gives a commit, kind and
ordered `locations` with roles, paths, names and line numbers. A
`static_call_path` or `keyed_dispatch` is a static candidate
(`epistemic: lower_bound`). Other callers or runtime targets may exist.
A `traceback` identifies one matching line out of two named definitions
(`epistemic: numbered_source`). The command returns no source text.

On any other exit the object carries only `status`. Retry an unavailable
service (1, `unavailable`), fix invalid input (2, `usage`) or check access
(3, `refused`). For exit 4 (`unresolved`), leave the question with the host
for its usual investigation.

## Suggest files for several questions at once

In a trusted Git checkout, `loom lookup batch` can answer several file
questions from one catalog. It reads regular Git blobs at the commit
checked out when the command starts. Local edits and untracked files
are outside that snapshot.

```bash
loom lookup batch --namespace code-repo --extension .py --json \
  'Where is parse_record defined?' \
  'Where is format_record defined?'
```

Pass up to 32 questions of 1 to 256 printable characters each. Omit
`--namespace` to use the indexed repository for the checkout's origin.
Choose a scope small enough for the [source limits](#use-local-source-with-a-file-catalog).
The command requests declarations and links once. It reads the listed
sources locally. If the catalog is incomplete, its commit differs from
HEAD or the sources cannot be checked, the command stops before search.

By default, the questions stay local. Add `--search-misses` to send a
multiword question to search if the catalog has no suggestion. Search
starts across the repository. If files outside `--extension` prevent
inspection of an unresolved behavior question, the command can search
once more with that extension. Each request can embed the question.
The command prints only files in the catalog. Repeated
identical questions share one lookup. A single word or identifier such
as `parse_record` uses only the catalog in either mode. An unchanged
file can still carry an older indexed revision. A preview that names a
different revision can leave the question open.

Each result names the evidence behind the suggestion. Inspect the files
before drawing a conclusion.

| Basis                         | What to inspect                                                                          |
| ----------------------------- | ---------------------------------------------------------------------------------------- |
| `catalog`                     | A local shortlist at the printed commit                                                  |
| `preview`                     | A shortlist from the live preview                                                        |
| `indexed_call`, `unique_name` | A possible caller and target in that order. A unique spelling alone cannot prove a call. |
| `compare`                     | Alternative files with suggested line numbers                                            |
| `hits`                        | Search hits in rank order when no file stands out                                        |
| `open`                        | No suggestion. Continue with a separate lookup.                                          |

With `--json`, `results` follows question order. `searched` indicates use of
live search. For `compare`, each array in `lines` gives one-based line
numbers for the corresponding path in `files`. When two questions follow
a reported observation, `compare` can also include a `symbols` array for
each path. An empty array means there was no useful match of that kind.
The command omits the question and source lines.
Exit 4 means the catalog was unavailable or
at least one question stayed open. A batch with suggestions can still
miss relevant files.

## Find files with the Python code tool

The Python code tool requests one file preview for a question such as
“Which files implement message dispatch?” or “Which file defines Reader?”
Use `search` with a question of up to 256 characters that asks which
files define or implement a single name or a two-word topic.

```python
result = await tools.execute(
    "loom_code_lookup",
    {"kind": "search", "target": "Which files implement message dispatch?"},
)
```

The tool searches the full question for a two-word topic. For a single name,
it searches the name alone. Both searches turn off reranking and model legs.
The server may embed the query. From the eight requested hits, the preview
shows up to three files with up to three verified opening lines each.
A file without verified source keeps its location.
Check the revision hint before reading a larger range.

The tool suggests files to check first with the optional
`candidate_result_indexes`, a list of zero-based positions in `data.results`.
The [Python host](#select-implementation-files-in-a-python-host) applies
additional declaration checks to its `shortlist`. For example, the tool can
suggest both a module function and a method with the same name while the
host suggests only the module function.

A fresh, low-risk preview can show a single suggested implementation
ahead of tests or a verified Python module declaration ahead of a method
or property with a similar name. When no result names a symbol and every
opening is blank, the one file found by both text and vector search can
lead vector-only hits. The other files keep their order. Scores, warnings
and trace stay intact.
The tool omits the suggestions when the full reply and indexes
would exceed the character limit. Longer requests and questions about behavior
use ordinary search.

## Select implementation files in a Python host

When the next step needs a file name, the host can check the index before it
asks a model to choose. Pass a search question or a definition name and one
code namespace. The SDK sends the query text to the server.

```python
choice = await bot.code.file_selection("RecordReader", namespace="code-repo")
if choice.path is not None:
    print(choice.path)
elif choice.preview:
    # Inspect the search warnings and evidence before deciding what to read.
    print(choice.shortlist, choice.preview["results"])
```

For an identifier with a capital or underscore, or a qualified name, the
host asks `code.symbol` for locations. A single unambiguous implementation
definition matching the spelling and requested scope supplies `path`.
Python stubs and TypeScript declaration files cannot supply an implementation
path or a shortlist entry. Check the indexed revision before editing a checkout.
Keep `definition` for the original reply and its trace.

A miss or ambiguity costs a second request. It returns the same `code.search`
preview as a question, which goes straight to search. The host keeps
the complete `preview` for a model or a person, including any abstention,
partial results, source locations and revision hints. The SDK requests
neither model reranking nor text generation. The server may embed the query.

For a short behavior question with several words, `file_selection` can
retry search once if a fresh, low-risk preview has no suggestion and
other file types block local inspection. The retry uses the extension of
a source catalog that covers the repository at that extension, with no
directory prefix. Both replies must match the organization, namespace
and catalog commit. Identifier, path, definition, test and documentation
requests keep the first search. The SDK checks for a single operation
or an observation followed by two behavior questions. When it detects
several tasks, it keeps the first search. Checking the scope does not read
deferred sources.

`choice.previews` holds the search replies in request order, including
their trace IDs. `choice.preview` is the reply used for suggestions. If
the retry is incomplete, stale or outside the catalog, the caller keeps
the first preview for inspection.

For triage, `shortlist` suggests the definition path or a tuple of likely files.
A search suggestion needs a fresh, low-risk preview and a common revision.
For an explicit question such as `Where is factory.readFrame implemented?`,
a single exact symbol can supply the path. An implementation question also
needs a matching nested function opening in the script. The caller still
gets the preview. Ordinary topic searches rely on both lexical and vector
support for each proposed file. The leading source
file can match a word by its file name, plural or prefix. A competing
file or directory name can rule that out. Several names in the question
can point to distinct owners in the index. A question naming one declaration
can also get a suggestion when that declaration is the only preview result.

For Python files the host checks the spelling and indentation of a declaration
against the indexed symbol. A bare name can favor one module declaration over
methods of the same name. Otherwise matching functions and methods stay in rank
order. A topic can match words in a class, member or module name. For example,
`XML field helpers` can point to `XMLReader.read_field`. A compound module name
can take precedence over a broader filename when the opening repeats the phrase
and the file ranks first in text search. A question about two declarations can
match one by name and the other by the words in its name.

A single name cannot settle an exclusion or a separate follow-up.
A preview can support a question with one condition when its opening
matches the action and a word specific to the condition. A name such
as `Query.when` in a definition question still names a method. The preview
keeps its evidence in every case.

For a topic such as `read frame`, the host can suggest a Go package function
such as `ReadFrame` or a TypeScript module function such as `readFrame`. The
function name must match two distinct words in the topic. The host checks the
indexed scope and spelling against the path and the first source line, which
must show a simple signature and the opening brace. This check skips methods
and runs only when the question names no symbols and the preview has no
Python implementation files.

A report with two questions can point to one top-level Python function.
The first preview hit must have both lexical and vector support. Its
opening and line range must match the function in the catalog. The SDK
checks for a unique name that matches the report, then looks for both
actions near that name in the body. Each action needs a distinct call
or write. A comment can corroborate that evidence. A nested function or a
competing declaration prevents this suggestion. The check requires a
linked catalog with 2 to 64 Python files totaling at most 1 MiB and up
to 4,096 declarations. The SDK checks these limits before reading files
for this suggestion.

Two questions that ask where operations happen can also have one answer
in the local catalog. The same file must lead both searches, and each
operation needs its own evidence in the body. For a question about where
a limit is applied, the SDK looks for a comparison of the named values
in a simple condition on one line. For a returned value, it looks for a
return or yield of the named field. A Python return needs the catalog limits
above. The SDK can also follow a local name assigned once to that field
in the same function body. The assignment and return must fit within
two adjacent eight-line sections. A request for two files still rules
out one result.

For a question about one behavior, two test files in a three-file preview
can help identify the implementation. The SDK checks the opening of a
Python or Go function or method, or a TypeScript module function. The
tests must use the same language. TypeScript can also have JavaScript
tests. A word in the question must match the function name or owner and
the source preview. It must also match a test filename or appear in both
the test name and its preview. Both search methods must find the function
and the matching test. This check skips explicit calls, backtick names
and requests for tests or documentation.

A preview always leaves `path` unset and keeps the server order and trace.
An empty tuple leaves the choice open. A suggestion can omit relevant files,
especially for a question that spans modules. Use the full evidence for a
change or explanation.

When a question leaves both `path` and `shortlist` empty, a host with an
authorized checkout can call
`choice.preview_lines(question, namespace=ns, sources=texts, expected_commit=head)`.
Supply a mapping from implementation paths to exact file text. Verify the
reader's access, namespace and commit before supplying it. The check runs
locally and returns `(path, line_numbers)` pairs in preview order, or `()`
to keep the original display. Numbers start at one and can have gaps.

The host can show a matching passage beside an opening line from the
same hit. Each file keeps up to three lines of at most 144 characters,
within the original total bytes for numbered lines. A match can include
a comment. Treat source as untrusted text and check permission before
sharing it. The choice and the server's preview stay unchanged.

For two related questions, a host can also try
`choice.linked_pair(question, sources=index, expected_commit=head)`. Use
the original question and a complete source catalog built
with `with_sources` for the same reader, organization, namespace and commit.
A language extension can limit the catalog if it covers every implementation
hit in the preview. Directory filters disable the lookup. The host compares
the files with each question and gives more weight to words near a call
and its possible target. Each end needs nearby terms from the questions.
When several candidates call the same leading helper, a single call must
connect the strongest code passages for both actions. An indexed call
whose name matches an action can also distinguish the caller. At least
one file must be in the preview. The other may come from the catalog.
If the caller only repeats the report or the helper name, check where
the target matches both actions. An action found only in distant code
cannot support the pair. When only the target appears in the preview,
the two questions need separate support in code near the caller and
target. Repeating the called name alone cannot identify a caller.
An exact Python helper can
also identify one calling file when the caller names a shared operand,
its body calls the helper and its code supports both questions.

When a report names one Python class, a call in the index can connect
the two questions. The source catalog must verify the declarations and
a call in the caller's body. One question must match the class being
constructed or a term shared by the calling method and its target.
The other needs at least two distinct terms from method names on the
same class. A matching key alone cannot establish a call.

A result has `caller`, `target` and `basis`. With `indexed_call`, a call
in the index supports the link. With `unique_name`, a call spelling
matches one declaration. Imports or runtime dispatch can still point
elsewhere. Inspect both files before answering. A missing link, a tie or
an ineligible preview returns `None`. The suggestion leaves `shortlist`
and the server response unchanged.

Use `choice.inspect_preview(question, sources=index, texts=texts,
expected_commit=head)` when you want to try both steps. It returns
`(pair, ())` for a suggested call or `(None, lines)` for a comparison.
If neither has enough evidence, it returns `(None, ())`. It reuses
the passage scores during this call and discards them when it returns.
A preview containing only tests can suggest lines but cannot establish a call.

With the optional parsers in the Python SDK's `scip` extra, two questions
about one observed problem can identify a caller and a helper whose name
matches the report. A passage near the call and one near the helper's
declaration must each score more than half their file's score. Each
function body must match a distinct action from the questions.

With the same parsers, two indexed calls can identify a helper even when
the report omits its name. For example, two nearby functions might both
test the helper's return value. The SDK checks both conditions in the
supplied source. For a question about what happens before or after an
operation, the functions can instead pass opposite values for a boolean
parameter. The SDK checks the arguments and the condition that tests the
parameter. Inspect the suggested files to confirm which branches run.

For a Go report that contrasts two outcomes, `inspect_preview` can
connect a struct to the default check for a callback field. The preview
must have one implementation hit that shows the struct declaration or
the start of its Go doc comment naming the type. The local source must
show a method returning the check's result when the field is nil.
The callback type, the indexed call and an error message in the check
must support the same explanation. The suggestion uses `indexed_call`.
Inspect the method and the check to see which branch applies.

When a Python preview shows a function and an imported class's initializer,
`inspect_preview` can connect a field write to a named exception handler.
Each file must lead a separate question on terms in its code. The SDK
checks the indexed call, the import and the initializer's `except` clause.
It also checks that a method result from the instance feeds the field
write. A class name alone leaves this choice open. Read the two bodies to
confirm which branches run for the reported input.

For a field on a named Python class, `inspect_preview` can suggest an
`indexed_call` pair when the preview shows both a method and a helper.
It checks both openings and file digests. The method stores the result
of a call to an imported function in the field. The index links that
call to the function, whose normal return expression passes its input
to the visible helper. Other branches can return a different value.

For an open search, `choice.candidate_lines(question, sources=index,
texts=texts, expected_commit=head)` compares the implementation hits
with passages in the same catalog. Supply the text mapping used to build
the catalog. The host checks each selected file against its digest and
any opening lines from the preview. A mismatch or a missing file cancels
the comparison.

For a question about a Python package attribute such as `cargo.tracking`,
the host can show the matching check in `__getattr__` and the imported
helper its branch calls. Both files can be outside the preview. The
catalog must link the getter to that helper. A nested getter also
needs a factory that returns it and a package assignment that calls
the factory. The host checks direct assignments and writes such as
`setattr` with a literal name. A competing module can change the import.
The catalog checks the paths of excluded Python files for that conflict
without reading their contents. These lines suggest where to read.
An earlier branch, a decorator or a dynamic write can still change
the result at runtime.

For two separate questions about the same observation, the host can
compare a preview hit with another file in the catalog. Each must lead
one question on words found in code. Together they must also be the two
strongest code matches for the report. The extra file needs a match in
code beyond the terms in the observation. The host checks the opening lines
of every implementation hit, including those it leaves out. A tie at
either decision leaves the preview open.

When the preview stays open, `choice.preview_evidence(question,
sources=index, texts=texts, expected_commit=head)` can compare two or
three files already in the preview. Use a short observation followed by
two separate questions, each ending with a question mark. For example,
“A parcel amount turned negative. Where is the value checked? Which
operation returns zero?”

The result preserves the order of the implementation hits. Each entry
contains a `path`, up to three function or method `names` and up to three
one-based `lines`. The names and lines are independent hints for that file.
Check the definition and its callers before drawing a conclusion. The
method verifies the file contents and the opening shown in the preview.
Names require a matching declaration and line range in the source.
For Python, the standard parser identifies docstrings. The comparison
prefers matching lines of code when it finds them and can still show
comments or docstrings when those are the only matches.
Go, Java, JavaScript, Rust and TypeScript
use the optional parser grammars in the `scip` extra.
An empty result leaves the original preview available.

For a Python decorator, the comparison can show a default option and
a condition that tests the same option. Name the decorator with `@` and
ask where the default is used. The decorator must forward the option
unchanged. The reader must import the registration key and check the
option while iterating over entries for that key. This compares source
lines. Check the registration and the reader before inferring which
handlers run.

With the optional parser grammars in the `scip` extra, a Go or JavaScript
preview can compare a field assignment in a caller with the read and a
guarded action in the target. This requires two related questions and one
matching indexed call between files. A conflicting assignment can rule
out the comparison. For two Go methods on the same receiver type,
`inspect_preview` can return the indexed pair once the comparison succeeds.
Both method declarations and the type must match the source in the two
files. Use `candidate_lines` to see the excerpts. Check both before
deciding whether the field has that value at runtime.

A quoted message can score higher than the code that produces it. When
that happens, the comparison can reserve a slot for the strongest match
in code. For two related questions, it can also show alternatives if
there is no supported caller and target pair. The candidates must contain
a distinct term from each question. A single search hit that leads or
ties for the strongest passage keeps its place.

When every hit is a test, the comparison requires a single strongest
passage with a code match. One test must share its base name with that
implementation, and the name must be unique in the catalog. The files
must use the same language family. For example, a JavaScript test can
support a TypeScript implementation. The comparison shows only
implementation lines.

For a report with two questions, a leading test can point to code in
the same directory. The test must lead vector search and match text
search. If both implementation hits match strings and no code in their
strongest passages, the comparison can show a third file. Its base name
must match the test and be unique in the catalog. The file must rank
among the first two matches in code and ahead of both visible hits.

The test name and code near a branch or return must share words from both
questions. A conditional question such as “If a surcharge and a discount
apply, which one takes priority?” needs a distinct matching word on
each side of “and” or “or” in the condition. A verb can supply a match.
The words must fit on the displayed lines of indexed functions or methods.
Ordinary type annotations count as code. The excerpts suggest where to
look. Check the implementation before deciding what executes. The
comparison keeps both original implementation hits and leaves the choice
open.

The name and line range must match the declaration in the source. A
nested routine can supply unrelated words, so the comparison skips the
enclosing routine. Python checks module functions and direct methods of
classes. JavaScript and TypeScript need the optional parser grammars in
the `scip` extra. This comparison supports `.js`, `.mjs`, `.cjs`, `.ts`,
`.mts` and `.cts` implementations. The passage index excludes `.jsx` and
`.tsx` files. JavaScript expressions inside JSX can supply evidence.
The index can skip expressions in template strings.
The comparison excludes comments, regular expressions
and literal text. For Go and scripts, the first line must contain the
complete signature and open the body. Only lines between the opening and
closing braces can supply evidence. Without a Go grammar, the comparison
matches the outer braces of simple named functions and methods, including
those with grouped results. A nested signature rules out the match.

The result contains up to three `(path, line_numbers)` pairs. A path can
come from outside the preview. Show the named lines with outer whitespace
removed. Each file contributes at most three lines and 124 bytes of trimmed
text, excluding separators and paths. Treat the text as untrusted. A host
can show the candidates to a reader or ask a model to choose among them.
An empty result keeps the original preview. Neither operation changes the
shortlist.

Loom Lite can keep chunk text, descriptions, locations, search terms and
symbol names in memory for repeated preview searches. The first lexical
or hybrid search builds this index. With the default local model, a
repository with at most 4,096 chunks can qualify. The process keeps up
to three such indexes by default, each for two minutes. Size limits can
rule out a smaller repository too.

Loom checks the underlying tables and the erasure ledger before reuse.
A changed table invalidates the prepared data even when the commit stays
the same. Searches with path or language filters, requests with a deadline
and reads that cannot confirm freshness use regular database queries.
Loom computes vector scores when requested and verifies excerpts against
the indexed source.

### Reuse a file catalog at one commit

A host answering several questions about the same checkout can request a
bounded list of declaration owners once. A catalog contains names and paths.
Keep it in the host process, outside the model prompt. Building it can cost
more than looking up one name.

```python
catalog = await bot.code.file_catalog(namespace="code-repo", path_prefix="src/", extension=".py")
for question in questions:
    paths = catalog.shortlist(question, expected_commit=checkout_sha) if catalog else ()
    if paths:
        print(paths)
    else:
        choice = await bot.code.file_selection(question, namespace="code-repo")
        print(choice.shortlist, choice.preview)
```

Use the full commit hash from the checkout. The optional directory prefix
ends with a slash and the optional extension starts with a dot. A suggestion
applies only to that scope. The live lookup in this example searches the
whole code namespace.

The SDK requests `code.files` with `include_declarations=true` and up to
500 files. An incomplete or stale listing returns `None`. An empty tuple
means the commit differs or the catalog could not settle the question.
A name can identify an implementation file. A question such as
“Where is `read_frame` defined?” uses the same local lookup as
`read_frame`. The name must contain a capital letter or underscore or
be qualified, and all matching declarations must belong to one file.
A question that asks for an implementation also requires every match
to be a function. A declaration alone can point to an interface that
another file implements.

You can ask two or three independent questions in separate sentences,
such as “Where is `Resize` defined? Which file declares `Rotate`?”
The catalog checks each name separately and returns paths in question
order only if each question identifies a distinct file. A condition or
a follow-up about behavior rules out this shortcut.

When two class names identify two files, one name can describe a
symptom. For example, “My TicketLog shows two entries, but the screen
displays one. Where does AccountData load the balance?” asks about
AccountData. The catalog can suggest its file alone. To inspect both
files, name both classes in the request. For an equality comparison,
the catalog looks for an equality method on the class. In Java, an
anonymous object in a field initializer can share its enclosing class
name in the index. Check the method in the source.

Two named endpoints can identify two files. A topic can match a
module and its declarations. A filename that only names the destination
of a later action does not suffice. For example, “decode a frame and save it
in the ledger” can refer to a decoder outside the ledger module.
When several files compete, a report about invoices can match
the invoice module even if the question asks where the service
rejects duplicate orders. If another file declares a function named
`reject` and the invoice declarations do not mention the operation,
the SDK can leave the choice to the caller. A pronoun such as “its”
can refer back to the report.
For a two-word topic, one word can name the file and the other a declaration.
A type and an action shared by at least three of its methods can also point
to one file. Competing filenames or directories can rule out the suggestion.
When a topic includes a condition such as “while writes stay ordered” or
“without blocking”, the catalog leaves it to a source lookup. A matching
name alone cannot establish how the code behaves under that condition.
For common location questions such as “where is” and “where does”, the
SDK withholds a suggestion when there are fewer paths than questions.
A request such as “which two files” also rules out a list of one or
three paths. A request for two methods needs more than one filename
match. The count alone cannot tell which path answers each question.
These are suggestions for what to inspect. Verify the relevant source
before editing or explaining a dependency.

For repeated questions about a handoff, pass `include_links=True` to
`file_catalog`. This asks the server to check for calls and inheritance
between files. The catalog can suggest a pair when it finds a named
endpoint, matching words at the other end and a link between the two.
For example, a question can name `send_batch` and describe the packet
encoder it calls. If several pairs match, use live search. The extra
read and response bytes apply only when you ask for links.

With a complete Python source catalog, a reader can inspect
`index.declaration_evidence(question, expected_commit=head)` when a report
names a class or decorator and asks two related questions. Build the
catalog from the same reader's authorized checkout. Directory filters,
a mismatched commit or ambiguous declarations leave the result empty.
Request `include_links=True` when building the listing to inspect calls.
The lookup checks declarations against the supplied Python source at
setup. It needs 2 to 64 files, at most 1 MiB in total and at most 4,096
declarations. If the candidate files need more than 256 KiB of additional
parsing, the lookup returns no evidence.

Each item has a `kind` and two inclusive ranges, `origin` and `related`.
For `indexed_class_call` and `indexed_member_call`, the ranges cover
the caller and target declarations. For `matching_key_spelling`, they
cover the named declaration and a short section in another file that
uses the same spelling. Each section needs eight lines of context inside
the function or method that reads the key. Two separate sections can
match. The lookup declines overlapping sections or a repeated spelling
in the original or displayed section, even in a comment. Inspect the source to
check binding and runtime behavior. The lookup runs locally and leaves
the shortlist unchanged.

A fresh listing can omit all requested links if the graph read times out.
For a complete Python listing of at most 1 MiB, the source catalog can
still check a call between two modules in the same package. It checks the
indexed declarations, the import and how the caller uses the result.
For example, a caller can check a sequence before recording a type error
or pass a converted value to a form encoder. The check uses the checkout
you supplied and adds no links to the catalog. An explicit empty list,
partial link data or a directory filter disables this check.

Ask about the result directly, for example “Where does the thumbnail
calculate the scale, and where does it use that scale to resize the image?”
The Python client follows a helper call passed directly to a method or
through a single local variable. The helper and the method must act on the
same input. For a live suggestion with local sources, the first two hits
must also identify the checked declarations by path, name and line range.
The search preview stays available when the argument differs.

These are static locations. The client does not run the package. It
checks direct imports and visible base classes, including simple aliases.
A class decorator or an explicit metaclass on the class or a visible base
rules out a match. So can a direct write such as `setattr(self, key, value)`
or an assignment that gives another name to `self.__dict__`. This check
cannot follow arbitrary aliases, generated classes or changes at runtime.
Use live search when the client cannot establish the call.

If a complete listing omits call links, an unrelated module can still
contain code that updates an object through a parameter. For a direct
call between top-level functions such as `rates.convert(amount)`, the
client checks imports from both files and the package initializer. It
can set aside a dynamic write through a parameter only when that module
lies outside these imports. This check covers a single package at the
root or under `src/` and follows at most 64 modules from each end. An
uncertain local import or a reachable write leaves the call unconfirmed.

In a JavaScript or TypeScript listing, the same option can also locate a
nested function by its enclosing name. For example, if `factory` declares
`readFrame`, try `catalog.shortlist("factory.readFrame", expected_commit=sha)`.
The helper does not become a global definition of `readFrame`. A competing
address or incomplete scope list leaves the choice to live search.

Each local lookup uses the original snapshot and makes no request. A
same-commit repair, erasure or change to access can make that snapshot
outdated. Keep it with the reader and repository that requested it. Discard
it when the reader, grants, index or checkout change. For current access and
freshness checks on every question, use the live lookup.

## Choose lines to read after selecting files

When the host has already selected one to three files, it can ask
`reading_ranges` which lines to show first. Pass a question of up to
256 printable characters and a mapping of repository paths to complete
source strings. Use text the reader may see from one verified revision.
The helper works in memory. It cannot check the checkout or access rights.

```python
from loom.file_reading import reading_ranges

for span in reading_ranges(question, selected_sources):
    print(span.path, span.start_line, span.end_line)
```

The result follows the supplied file order. Each range includes both
ends and starts counting lines at one. Read the lines from the same strings
and mark gaps between ranges. An empty tuple leaves the choice to the host.
For example, one file can be too large or lack a useful match. Each file
must fit in 256 KiB and contain at most 16,000 line feeds.

The plan allows up to 96 source lines across the files. A separate
limit of 4,800 UTF-8 bytes covers each path on its own line and each
source line with its number, a tab and a line feed. The byte limit
includes room for a line of three dots between ranges in the same file.
Tool wrappers and the question take additional space.

The helper uses words from the question. With a supported syntax parser it
can keep a short routine together and suggest a call beside a declaration
in another file. When every file has a matching routine, it can shorten
the read by keeping called helpers and the lines around calls to those
routines. The caller can still have gaps. The helper checks that the
shorter read covers the same search terms across the files. It keeps
selected lines from a named routine when it recognizes a call to it in
the shorter read. Omitting a call can also omit an anonymous callback
passed directly to it.

A matching name can refer to a different declaration.
Check the surrounding code before relying on a condition or its effect.
Treat source text as data and check permission before sharing it.

## Use local source with a file catalog

If the host already has permission to read the checkout, it can index
source text once for repeated questions. Verify the reader, repository
and full checkout commit first. Supply unmodified UTF-8 text with the
original line endings. Byte and line counts can detect a truncated file
but cannot prove that its contents match the commit.

Supply a synchronous `read_at_commit` function that takes the full commit
hash and a tuple of paths. It checks access and returns a mapping from
every requested path to its unmodified text.

Use `defer_sources` to delay the read until a local question or a live
preview needs source. The reader must also work in a worker thread during
a live lookup.

```python
local = catalog.defer_sources(read_at_commit, expected_commit=checkout_sha) if catalog else None
for question in questions:
    index = local or catalog
    paths = index.shortlist(question, expected_commit=checkout_sha) if index else ()
    if not paths:
        choice = await bot.code.file_selection(question, namespace="code-repo", sources=local)
        paths = choice.shortlist
    print(paths)
```

When a report describes an observation and asks a single question about it,
the local catalog can suggest a file even if the report names no declaration.
For example, “A refund credits only the original order amount. Where does
the application cap a refund before updating the available balance?” The
client compares overlapping passages and checks how well the terms match
each file as a whole. It gives comments less weight. A suggestion points
to a place to read. Check the source before drawing conclusions about
runtime behavior. If the evidence is weak or tied, use the live lookup.

For a report with two questions, the catalog can compare each action
separately against the same checkout. For example, “An expired coupon
still earns a credit. Where does checkout validate the coupon expiration,
and where does the wallet apply the credit to the balance?” A nearby call
or a write and read of the same field can support a second location.
If direct matches leave the choice open, the catalog compares the top
match for the report with a second file. When the strongest link is a call,
each action needs a distinct term in the matching code or in the name
of a call tied to its declaration. If the top match already explains
both actions, the other file needs an action term in code beyond the
observation. Repeated log messages cannot supply that term.
Without a link, an action needs a code term beyond the observation
unless both files share a code term specific to that action.
For a single file, each question needs a distinct code term beyond the
observation. The best passage for the report must support both actions,
or it must support one and a second passage must support both.
With two separate questions, a report can also describe an action
the program skips. One file can answer both questions if it leads
each one on code terms, leads the full report with and without prose,
and has evidence of both actions near control flow. For Python, words
in a function or class signature alone cannot establish either action.
Two questions about where operations happen can share a file when
the code supports both. A request to skip files still limits the search.

When a question asks when a recipient from the
observation gets a value, the same passage may call one helper to store
it and another to send it. In a close comparison the recipient name
alone cannot distinguish the helpers. Look for the action in the call
name as well.
This is a reading suggestion. Use a graph lookup to verify a call.
The comparison requires at least two implementation files and supports
Python, Java, Go, Rust, JavaScript and TypeScript. It skips incomplete
indexes, including a scan that exceeds 524,288 terms, 131,072 distinct
features, 32,768 sites, 8,192 links overall or 96 links for one pair.
The comparison stores digests and positions for words, along with the
paths, links and scores it needs. The client can still use other checks
when this one declines.

For one behavior, state the symptom first and ask one question about
what the code does. The client can compare the symptom, the action and
the full request in the same 16 lines. For example, “After a network
interruption the stream resumes with a broken frame. Where does the
decoder skip damaged frames and recover the next complete frame?”
A repeated subject alone cannot identify the action. When the strongest
passages are in different files or are too close to call, this check
leaves the question open.

These comparisons match words. They skip a report that names an indexed
class or another declaration with a distinctive spelling, and a report
that fits one of the narrower checks on this page. An annotation counts
as a name when it is indexed, has a capital or an underscore, follows
“marked with” or a similar phrase, or stands beside the word “decorator”
or “annotation.” With two questions, they also skip a capitalized name
that a question gives as the one who acts, as in “where does Ledger
apply the credit,” even when it is not indexed. A word in capitals such
as JSON does not count as a name, and neither does a single capitalized
word at the start of a sentence. A question without a report, or one
whose words single out one file, can still get a suggestion from the
whole-file match after a narrower check declines.

For a Python validator, give both the accepted and rejected spellings.
For example, “Our validator accepts Red_Box but rejects Red_Box_.
Which rule forbids the trailing underscore, and why does the accepted
label keep its case?” The client checks a literal character pattern
and a caller that discards the validator’s result and returns its
original argument. The caller must also rank first for the report.
This check uses linked declarations in a verified snapshot of up to
1 MiB. It reads a limited set of string operations without running
code or patterns from the checkout.

For a Python function that caches a collection before filtering it,
name the collection and filter. For example, “Our playlist groups tags
of music entries during playback. Where is the complete list saved
for reuse before a tag filter limits the result?” The client checks
that the function stores the unfiltered list on a cache miss and then
filters the local value. If the report alone names a file, its name cannot
establish the order of those operations.

For a Python callback order question, name both registration functions
and distinguish the local callback from the shared one. For example,
“My temporary add_once filter and the shared add_policy filter both
change a parcel. Where is the temporary filter registered and what
sets the execution order?” In a verified source snapshot up to 1 MiB,
the client can suggest the requested registration and the method where
two successive loops pass along the same value. If the client sees
only the two registrations or a computed write can replace a method,
it withholds the suggestion.

The catalog checks named declarations first. In TypeScript, local `shortlist`
can follow an exported interface's default type argument through a
named import and suggest both the interface file and the sibling file
that declares the type. It can also suggest the file where a named
function keeps callable entries in an object. For example, “Where does
`collectHandlers` exclude non-function entries from the handlers?”
needs an indexed function that checks and copies the same property to
a new object.

For TypeScript wrappers, name the collection, the wrapped method and
the expected nesting order. For example, “We added several interceptors.
Where do they wrap the send method, and where is the wrapping order set
so the first interceptor is outermost?” With `include_links=True` and the
Python SDK's `scip` extra, the client checks the default import between
sibling modules. It follows the mapped functions to the returned method
and checks how `reduce` or `reduceRight` nests the calls. This check
requires a single matching pair, up to 32 `.ts` files, at most 128 KiB
of source and at most 128 links. Verify runtime changes to the array
or its methods separately.

With a deferred reader, `file_selection` waits for the live preview before
reading the checkout. It skips the read for an exact definition or when
no local check applies. Even a preview that suggests files can need source
to verify a named class, a method's role or the use of a return value.
The first successful read builds the full source index. Reuse it only for
the same reader, grants, repository, index and checkout.

An eligible `shortlist` call reads synchronously. During `file_selection`,
the client runs the reader in a worker thread and waits asynchronously.
Overlapping lookups on the same deferred reader share that read. Cancelling
one lookup leaves the read running for the others. In both APIs a reader
error reaches each waiting caller. An incomplete mapping yields no source
suggestion. A later lookup can retry either failure.

To manage reads yourself, `source_paths_for(question, expected_commit=checkout_sha)`
returns the entire eligible list or an empty tuple without making requests.
An empty tuple skips the local source read. A live preview can still supply
enough evidence to trigger a deferred read.

For `declaration_evidence`, `linked_pair` or `candidate_lines`, build a
`SourceCatalog` with `with_sources`. These checks require a catalog without
a directory filter. Keep the same text mapping for `candidate_lines`.
After one catalog request, this example reads the Python files once.
Only questions with an empty local shortlist go to the server.

```python
ns = "code-repo"
catalog = await bot.code.file_catalog(namespace=ns, extension=".py", include_links=True)
if catalog and catalog.commit == checkout_sha and catalog.source_paths:
    texts = read_at_commit(checkout_sha, catalog.source_paths)
    index = catalog.with_sources(texts, expected_commit=checkout_sha)
    if index is not None:
        for question in questions:
            paths = index.shortlist(question, expected_commit=checkout_sha)
            if paths:
                print(paths)
                continue
            choice = await bot.code.file_selection(question, namespace=ns, sources=index)
            if choice.shortlist:
                print(choice.shortlist)
                continue
            pair, lines = choice.inspect_preview(
                question, sources=index, texts=texts, expected_commit=checkout_sha
            )
            print(pair or lines)
```

Inspect the suggested pair or lines before choosing a file. An empty result
leaves the preview for the host to judge. If the catalog or source index
is unavailable, use a live lookup for the question.

For a Python exception, the preview may show where an optional argument
defaults to `None`. When the report names that field on the caught error,
`inspect_preview` can connect the operation a context manager wraps to the
handler that fills the field and raises the same exception. It checks the
indexed call, the import and both source bodies. A second matching
indexed caller leaves the choice open. This check needs the source texts.

Named declarations usually take precedence. In a Python-only catalog,
the source index checks the operands for a default path built from a root
and a field even when a filename matches. It also verifies supported pairs
of constructor questions even when both class names identify files.
For two Python classes in different files, name the field and encoding
or describe the decoding error and the prefix check. For example,
“Where does Importer get the title, and which encoding does Record try
if the bytes are not valid UTF-8?” Another example is “How does Reader
report a decoding failure and where does Predicate check for a match at
the start of the text?” In Python source catalogs up to 1 MiB with the
optional parser installed, these checks take precedence over names.
For the retry question, use UTF-8, UTF-16, UTF-32, ASCII or Latin-1.
Other encodings can lead to suggestions based on class names alone.
The check stops at a branch whose condition uses `and`, `or` or a
conditional expression.
If the catalog abstains, the source index can suggest files for a question
of up to 256 ASCII characters. It compares whole files, 48-term passages
and declarations.
Keep the live lookup for an empty tuple. Verify the source before relying
on a suggestion, especially for questions that span files.

In an eligible Python source catalog of at least two files totaling at
most 1 MiB, you can ask about fields of unequal length. Name the class,
counts and position. Write numbers as digits from 0 to 9999 or as words
from zero through twelve. Use single-word field names whose plurals
add `s`, such as `item` and `items`.
For example, “When we pass five items and two names, what does RowSet
use as the name for item four?” The client looks for a method that pads
the shorter tuple to the length of the first and returns the paired
values. The position must fall within the padded portion. Read the
method to find the fill value.

For a Python question that names two classes independently, the source
index can suggest a file for each part without a call between them.
For example, “Which method in Envelope separates the header from the
contents and which method in Basket rejects a negative invoice total?”
The Python parser checks the indexed class and method spans. In this
example, each method must contain a condition, a matching operation and
identifiers from its part of the question. A pair of file suggestions
does not establish a call or verify an example input.

A constructor can answer either part of a pair. For example, “Which
fields of a Label are converted to uppercase when it’s created, and
where does Resolver switch to the local copy when no mirror matches?”
The SDK checks that the constructor stores multiple converted arguments
and that the other class returns or yields the fallback after a failed
search. A report before the question can describe the available mirrors
and the selected copy. Both details must agree with the question.

For a prefix and a routing question, the SDK checks the characters
removed from the input and the value returned for a matching key.
A report of a wildcard mapped to `None` must agree with the prefix
and the mapping named in the question. Both constructor checks require
two classes in separate files and a Python-only catalog with at most
1 MiB of source in total.

A question can also name the class that creates an object and ask
about the resulting class. For example, “Where does Shipment create
a label from a decoded value and where does Label apply printer
defaults when rendering a packing slip?” The first method must check
the input before passing it to the constructor or using it to initialize
an object allocated with `__new__`. The second method must update the
same value it obtained from the named factory under the requested
condition. For a question about caching the string representation,
the SDK checks that `__str__` fills an empty field and returns it.
The class names must identify separate files. Check the imports before
inferring a call between them.

A Python lookup can connect a report to a question about the same
operation. For example, “A value equal to the lower bound fails a `Band`
check when I set `min_inclusive` to false. Which condition rejects equality?”
can locate the validator. The comparison in the checkout must agree with
the flag and the reported result. A description of an archive name or a
change in order after a round trip through `str()` can also identify the
split or sort when the fields and the operation agree.

For a Python checkout with `include_links=True`, two location questions
can name their classes directly. For example, “Where does Courier dispatch
the transfer payload and where does Ledger store the invoice balance?”
can point to the two class definitions. The index must show a call from
a method on Courier to the Ledger class. The client checks the import
and call in the checkout. Each action must match a method name, a call or
a check. The same method must use identifiers from that part of the
question. Verify the behavior in the suggested files before relying on it.

With `include_links=True`, “Where does the packer pass records through
when the format is unset?” can point to the Python generator alone.
The client checks that a flag controls the call and that the caller
returns the result. The generator must use `yield from` on the records
when the format is `None` and otherwise pack each record.
For a streamed download, the client also looks for a read in the nested
generator. It can follow simple local switches. Check the actual values
and runtime paths before relying on the suggestion.

With `include_links=True`, a Python question can also follow parsed
records into a lookup table. For example, “A ticket row contains several
entries. Where are the codes and fields split and where does the counter
select a key for a ticket without a label?” The SDK checks that the
parser appends each dictionary to the list it returns. The calling
property must store each record under a key such as
`ticket.get("label") or ticket.get("code")`. This expression falls
back to the code for any false value, including an empty label.

A Python report can also ask why a handler catches a raised exception.
For example, “My handler for an absent key runs when a record changes.
What does the update hook raise for a locked key? Why does my exception
handler catch it?” The client can suggest the file that raises the
exception and the sibling module that defines it. A top-level function
must raise a class from a direct relative import. The client follows
up to four local classes to a built-in exception. The raised class and
the built-in base must share a word from the handler description. If
several raises match, the check leaves the choice open. A matching
raise in an async function or package initializer can block a suggestion.
So can a function that imports the class locally or does other work before
raising. The suggested function must have a single raise after any
docstring. The package must have an initializer. A relative import in
a namespace package or a wildcard import can still block a suggestion.
This check compares names from relative imports in up to 64 Python
files, 1 MiB of source and 32 candidate raises. Check absolute imports
and any runtime changes to the exception classes separately.

For example, “Where does Board group its jobs and where does Bundle
aggregate exceptions into a single error?” can locate the method or
property that passes the jobs to `Bundle`, then the file that defines
`Bundle.__call__`. The client checks that the loop calls each stored
job and that the exception handler adds failures to the same list
passed to the exception raised after the loop.

A nested function can still leave a clear path across an imported call.
For example, “A column has an alias in a nested record. How does Mapper
pick the key and which helper splits the slashes?” The client checks that
the caller passes the chosen key and the returned dictionary to the
helper. The helper must split on the requested separator and assign the
value at the end of the path. The client can also follow a generator
into a context manager or a cached buffer into a loop that sets the
slice width for a zero size. These checks need the call link and both
Python sources. If two calls fit, use live search.

A formatting question can name the class that holds the value.
For example, “A service normalizes the number string 1.0.0 to 1. Where
does the formatter decide whether to remove trailing zeros, and how
does Number keep one series component?” The client checks that the
example matches the operation, follows the imported class and verifies
that the loop preserves the first component of the requested field.

A literal in a report can identify a default and its use. For example,
“I set `ORDER_TRACE=1`. Where is the environment setting read, and how
does the caller use the result when the audit flag is omitted?” With
call links and Python sources, the SDK checks the setting name, the
imported call and the assignment under a missing option. It can also
match a default for a media type to an assignment on a new object.
The report can name the environment or describe the default visible
before a read. The caller must use the same setting or receive that
specific default.
Check the suggested files to confirm the runtime behavior.

A question can also describe the two branches of a check. For example,
“Where does the Courier worker keep a list of receipts intact when
collecting exceptions and where does Ledger decide whether to wrap
entries under a batch number?” Here `Worker` must be the direct base
of `Courier` and no other declaration can match the combined name.
The first exception handler must append the checked value on one
branch and extend the same local list on the other. The next statement
must pass the list to `Ledger` directly or under a nonempty check.
Other uses of the list rule out this match. A method on `Ledger` must
return the entries either directly or under that key. Use one word
for the list name. The key and value must have distinct names of one
or two words. Write a space for an underscore and keep the exact spelling.
Each action needs two distinct word stems after the client sets aside
the class and base names. For example, `entries` and `entry` count as
one stem. In `batch entries` and `batch entry`, `batch` adds a second
stem and the exact names distinguish the key from the value.

With `include_links=True`, the source index can also locate a simple
error check in a nested script function. For example, “Where does
`readFrame` throw the stream buffer error?” can point to the function
body even if an interface in another file declares `readFrame`. The
catalog needs one matching local function and one interface member.
The opening condition and a literal error message must support the
question. A file suggestion does not establish which implementation
a caller uses.

In a Python source catalog, a question such as “Where is the input
key copied to the result when policy=KEEP?” can locate a copy inside
a conditional branch. The client checks the syntax of the comparison
and the assignment. The same key must index an input argument and
the local mapping returned by the function. A default parameter or a
mention in a comment does not establish the copy. A suggestion still
needs verification against the caller and its runtime arguments.

For a Go caller with one indexed call to another file, `shortlist` can
suggest both files locally with `include_links=True`. For example, “Where
does `Stream.PublishFrames` delegate frame validation and which helper
returns the decoding error?” needs both the call and a matching error
return. The caller must assign the helper's error. The helper must check
the named operation's error and return it directly. Inspect both files to
confirm the behavior. A missing link or competing call leaves the choice
to live search.

In a Python-only catalog with `include_links=True`, “Where does the queue
build its default cache directory using the root and its label?” can
identify the caller alone. You can also name the root in a condition,
as in “Given a root, where does the code join it with the queue label
to build the default cache path?” The client checks that the helper returns an
optional root and a fallback directory. The caller must join the root
with the queue label when the root is present and use the fallback
when it is `None`. The check skips helpers with more than 128 statements,
direct aliases or repeated tests on the same expression.

For an incremental decoder, ask “Where is the decoder's final output
added to the label, and where is its error policy chosen?” In a Python
catalog with `include_links=True`, the client checks that the property
combines the decoded value and final output from the same instance.
It follows the import to the class that sets the error policy. If you
report a replacement character, the encoding and policy must support
that example. Competing matches leave the choice to live search.

In a Python-only catalog with `include_links=True`, describe the trailing
delimiter and whether the query or fragment is missing or empty.
For example, “A trailing hash
sign remains in the URL with no values. How does the parser distinguish
an empty fragment from a missing one, and where does that difference
affect the bytes returned for the URL?” The client checks how the
parser preserves a missing value and how a method adds the delimiter
before encoding. The catalog must contain just one eligible call from
a constructor to a function whose name includes `parse`. The function must
be in a different file. The constructor must store its result in an
instance attribute. For a constructor that parses only strings, the
suggestion applies to the string branch. Other branches may copy an
existing value. The parser must return a `NamedTuple` defined in its
module. When the parser reads keyword options, the constructor must
forward them. The client checks direct writes and simple comparisons
against literal keys. A nested check that rejects a key or a bulk
update can prevent a suggestion. Inspect the source for computed keys,
changes in helpers and the values passed at runtime.

For a Python helper that returns an argument to a second call, name
the input and both operations. For example, “The thumbnail image looks
small. Where does the thumbnail calculate the scale and where does it
use that scale to resize the image?” The client checks the import and
call link, the value returned by the helper and the next call on the
same input. A matching pair lists the helper first.

For a question about a computed value, name the inputs and what the
caller does with the result. For example, “A shipment contains several
crates of parts. Where are the crates, boxes and items combined into an
integer total, and where does the counter scale it to the configured
capacity?” The catalog checks the fields in the sum and follows the
result into the division. It can also check a helper that strips quotes
from a named input before a constructor passes it to an encoder, or a
callback that replaces a value before the caller reads its collection.
These checks use Python source and a cataloged call between files.

For an encoder with several optional inputs, report both inputs and the
result. For example, “Our message arrived as XML even though we supplied
both JSON and XML. Which branch chooses the body to encode?” This check
requires a Python-only catalog and top-level functions named
`encode_<subject>` and `encode_<format>` in the same file. In a simple
`if`/`elif` chain, each branch must pass the parameter it tests for
`None` to the corresponding encoder. The reported format must be tested
first among the supplied inputs. The check does not verify the encoded
bytes.

A named parameter can also connect a lookup to an encoder. For example,
“Our shipment must reuse the label supplied in Parcel-Info. Where is the
label parameter extracted from the field bytes, and where does parcel
initialization pass that result as a keyword argument for body encoding?”
The catalog matches the full key, the collection, the byte conversion and
the parameter returned by the helper. The constructor must pass that
result directly to the matching keyword. The encoder name and arguments
identify its role. Check the encoder to verify what it writes.

For Python forms, try “Where are booleans and nulls converted to strings,
and how does the form encoder repeat the key for each item?” The catalog
checks the helper’s return values and follows each item into the list
passed to `urlencode`. For multipart uploads, ask “How is the filename
inferred from the file object, and where does it become the multipart
part’s filename?” The catalog follows the basename into the field’s
`filename` argument. A report can describe the submitted values or the
file object first. A repeated key must agree with the list in the report.
The name must come from the file object passed to the helper.

For a length calculation, describe both the saved position and the sum.
For example, “I attach a binary stream as an image. Which helper measures
its total length and restores the position, and where is that length
added to the rendered labels to size the image entry?” The catalog
checks a Python helper that saves the position, seeks to the end and
restores it. A fast path can read the same stream’s size from a file
descriptor. The caller must add that result to the length of the rendered
value. Read both files to check the stream behavior at runtime.

Two spellings of a version can identify a Python generator. For example,
“Our release includes blue9 alongside blue_4_7. Where is the legacy
alias emitted and where are the resulting names included in the local
bundle sequence?” You can also ask where the generator emits the alias
and where the names get added to the list of local bundles.
The client checks the version key, the two yields and
a linked `yield from` call on the imported module. This can distinguish
generators with the same name. Inspect the caller to verify the inputs.

For a byte order question, include the encoding and endianness.
A report with no encoding set and no byte order mark can match a
detector that checks a byte prefix and returns an explicit UTF-16 or
UTF-32 codec. The caller must pass that result to the same buffer’s
decode method. Check the runtime bytes before assuming which branch ran.

For a Python validation question, name the check and what the caller
does with its result. You can start with a report about the rejected
input or a callback you replaced. With `include_links=True`, the catalog
lists the helper first in both examples.

- “The reader accepts a list but rejects an iterator without reading a single item.
  How does the code tell whether a value counts as a sequence, and where
  does the reader rely on that check to flag a bulk type error?” The
  reader must check the input before iterating over it and record the
  error if the check fails.
- “The input column failed during binding after I replaced the record method
  with a number. How does the helper check whether a property is callable,
  and how does the column save that verified method for decoding?” The
  helper must return the same callable the column saves and invokes.

For Go output formats, name the format and the field. For example,
“In XML output, where are custom fields nested under a separate key
and where are clashes with the built-in zone renamed?” can point to
the writer and a helper in the same package. With `include_links=True`
and the Python SDK's `scip` extra, the client checks that the writer
passes the grouped map to the helper. The helper must move an existing
value to a prefixed key and delete the original. The writer must then
write the field or the result of a method on that field under the same
configured key. The method must take no arguments. Inspect the files
to confirm which settings apply at runtime.

For flat output, you can ask where a conflicting value moves and where
the writer reuses its key. Name the format and field in the report.
An abbreviated key can match a field when just one method on the record
uses that abbreviation as a parameter name. The method must assign the
parameter directly to the field on the record or a copy. Other uses of
the parameter rule out that match.

For a Go package setting, ask about its default and the effect of
setting it to zero. For example, “The parcel stays in the queue. What
is the default number of attempts? If I set it to zero, why does
delivery cancel?” With `include_links=True` and the Python SDK's
`scip` extra, the catalog can suggest the file declaring the positive
default and the file that checks it. The variable's doc comment must
match the report. One branch must pass the value to a call and the
other must pass a message that matches the reported effect. Another
use of the variable rules out this suggestion. If the declaration or
reader targets one platform, name that platform in the observation.

For a Go list that stays unchanged after a conversion fails, give the
integer type and the comma-separated input. For example, “My list of
unsigned 8-bit levels stays unchanged after I enter 4,256. Where is the
update deferred, and how does the error distinguish overflow from
invalid syntax?” The last number must be outside the stated range and
the earlier numbers must fit.

With the Python SDK's `scip` extra, the local catalog can suggest the
reader and the error formatter in another file. It checks that the
reader fills a temporary slice, publishes it only after the loop and
returns the failed element and its parse error together. The formatter
must check that error for `strconv.ErrRange`. The catalog declines a
competing conversion or a collection name that points elsewhere. It
checks one Go package of up to 64 implementation files and 256 KiB of
source.

A Go question such as “Where does the worker catch and report shutdown
callback panics?” can identify the file that protects each callback.
With `include_links=True` and the Python SDK's `scip` extra, the catalog checks
that the receiver's exit or shutdown method calls a loop in another file.
Each iteration must pass its callback to a helper that defers recovery,
invokes that callback and prints or logs the recovered value.

If you configured a function on the receiver, you can ask about both
calls. For example, “We configured a flush function for our worker.
Where is it invoked after the hooks, and where is a panic from a hook
caught so the remaining hooks run?” The catalog can suggest the method's
file and the loop's file together. It checks that the method calls the
configured field after the loop and forwards its argument unchanged.
A default may set the field only when it is nil.

When the SDK has its `scip` extra, a Java source catalog can answer
“Where does the encoder escape Unicode em dash and copyright sign?”
by looking up both character names. The client checks the Java syntax
for a comparison, the matching escape string and a write of the same
value. Both characters must occur in one branch chain. A mode in the
question must select the lookup table in that chain. Without the Java
parser this check supplies no suggestion.

With the same parser, a Java-only source catalog can locate a fallback
such as “No route is marked active. Where is the default route picked?”
The client checks that a loop over the filtered results sets a flag.
When the flag stays clear, the code must take the first unfiltered
match from the same receiver and add the same property to the same
collection. For a question about how far up a tree a check looks, the
client looks for a counter that bounds a loop over parent links.
Both checks require one matching method and its indexed line range.
They parse at most 128 KiB of candidate files in total.

For Python classes with the same name, `include_links=True` lets the
source index check a constructor call across files. For example, “Where
does `GroupCode` insert its default check before custom rules, and why
can the suffix `~pilot` skip the regular expression?” asks for two
locations. The client checks the import, insertion at index zero, literal
exception and guarded pattern match. Inspect both files to confirm how
the application uses the check.

When a factory chooses a default, include the existing setting and the
flag that enables the change. For example, “I enabled compression with
a format already set. During archive creation, which condition decides
whether the format gets changed to ZIP?” For Python, the client checks
that the factory tests the field and the flag together before writing
the constant to the returned object.

When a Python wrapper and a direct call behave differently, describe both
results and the input that fails. For example, “A report respects a filter
through the dashboard but returns the full dataset directly. Which default
controls this behavior? Why do multiple filters fail?” In a Python-only
source catalog of up to 1 MiB without a directory filter, the client can
suggest the file that forwards a different boolean default and the file
that rejects the collection size. It checks the return type and requires
one method that accepts the arguments.

The client follows simple assignments and conditional exits. For a direct
call to a named class, it skips subclasses with a base other than the
built-in `object`, even when the call has no arguments. It also skips
constructors it cannot verify and calls that pass an input field or a
local alias to the constructor. An earlier method check needs a visible
path through independent fields or
membership tests. The client skips checks that require a call it cannot
trace. Inspect other control flow and runtime overrides of the returned
class separately.

For a Python class that maps format names to converters, you can ask
“A Parcel record uses kilogram weights. Which converter rejects null
values before scaling the input to grams?”
The client checks the key in the class table and follows its import
to a function that checks the input before converting it. Inspect the
suggested file to confirm the behavior. A reference in a table does
not establish which function runs for a particular request.

With `include_links=True`, the Python source catalog can also answer
“Where does the canvas assemble a filtering pipeline from the image
effects, and where does it reverse their order?” It checks that the caller
builds a list from the named input and passes it to an imported class.
The constructor must store the reversed list and a method must apply
each item in turn to the previous result. If several calls match, use
live search.

For a Java trace, the input and result types can describe a call
without naming either file to inspect. With the Python SDK's `scip`
extra, the source catalog can suggest a caller and a static helper.
It checks the imports, declaration spans and parameter types. The
caller must return the call with its argument unchanged. The helper
must return a constant of the named class under a matching condition.
A question about restoring a setting needs a matching getter and a
setter in `finally`. Inspect both files to check the runtime behavior.
Missing syntax support or ambiguous calls leave the choice to live search.

A Java trace can also start with a builder option. For example, “Trace
`addMarker` from the builder to the write that prepends a prefix to the
CSV output.” The catalog can suggest the builder and output files when
it sees the option set a flag, the constructor copy it and a method
check it before writing to the same stream it passes to `CsvWriter`.
The classes must be final and belong to the same package. The builder
needs an empty public constructor with no arguments. The prefix must
be a private string constant.

For a Rust library, the Python SDK's `scip` extra can help trace two
operations past public methods in `src/lib.rs`. For example, “How does
the writer store the checksum and how does the reader check the offset?”
can point to the modules that receive the calls. The client checks
arguments and imports, then follows up to two calls inside each module.
Both modules must mention both details in code. If matching types lead
to different file pairs, use live search. Inspect the files to confirm
how the code runs.

For a report followed by a single question about Rust code, the SDK
can also suggest the library root. The first significant word of the
question must appear in a function name and a call. The expression with
the call needs two identifiers or parts of identifiers from the report.
The check covers one statement with simple calls. A condition can test
a field or a method result, including a match against `Some`, `Ok` or `Err`.
When both branches call the same function, one can pass the matched
value and the other a conversion of the original input. In that case
the value can identify the result in either branch.
The SDK skips explicit module and file scopes.
The function must match the indexed declaration and line range.
This check covers free functions at the root and inside one inline
module. It uses the optional Rust parser and parses at most
128 KiB in the root file and compares the report and question against
the other sources. A rival function or a close ranking can leave the
choice to search. Check the function to verify its behavior.

For a question about a lazy error callback, the Rust check looks for
an `Option` method that returns the value on `Some` and calls the
supplied `FnOnce` while constructing the error on `None`. For conditional
numbering, it checks that a formatter tests for a second item and passes
the index from `enumerate` to the writer only when that item exists.
The SDK checks the library root and candidate modules declared directly
in it, up to 128 KiB in total. The method must match its indexed name
and line range. Competing matches leave the choice to search.

To check a search preview locally, pass the result of `with_sources`
as `sources` to `await agent.code.file_selection(question, namespace=ns, sources=local)`.
The live call sends the usual query. The client can check an undecided
preview against the local ranking without sending source, hashes or paths.
Use the same authorized reader, repository and checkout throughout.

For a report followed by one location question, the client can check
which implementation branches on the reported inputs. For example, a
description of a damaged parcel and a question about its backup carrier
can match a condition that uses both details. The client checks identifiers
in code, including the words in a name such as `backup_carrier`. A comment
alone cannot establish the match. One file must stand out across the
checkout and appear in both search rankings at the catalog commit.

This check uses the optional syntax parsers for Python, Go, Java and
TypeScript. It covers a single language and up to 1 MiB of source.
Both compiler and syntax records need to match a local declaration by
name and line range.
A suggestion identifies a file to inspect. It does not establish that
the branch ran.

A report can name two classes even when the question asks about one.
For example, “The TicketLog shows a stale balance. Where does
AccountData load the balance?” asks about AccountData. The SDK can
check the requested Python class and method against the catalog.
The live preview needs two distinct identifiers that stand out in prose,
such as `TicketLog` and `AccountData`. A single capital at the start of
`Ticket` or `Account` does not qualify. The report must be a simple
statement about a named class without a location constraint.
Use a direct observation such as “shows a stale balance” or a comparison
such as “TicketLog and AccountData disagree”. The live check skips a
lead with “I” or “we” because it may ask for another location. An exact action
and a complete implementation in the live preview can identify a single
file without a source read.

A question can also come first. In “Where does TaxService record the
pending charge? My OrderPage returns a receipt.” the second sentence
describes the observation. With local Python sources, `local.shortlist`
can suggest the file that defines TaxService if a direct method contains
evidence for the action. A direct question can name a class such as
`Ledger` in a report that also names `OrderPage`. A first-person setup
sentence or a reference to a test run can supply context. Asking for the
tests themselves still needs a separate search.

A test can supply the context in “We switched a test to OrderPage.
How does JobRouter decide whether to await the callback’s result?” With local Python
sources, the SDK checks that a method on JobRouter tests, conditionally
awaits and returns the same result. For a per-instance size limit,
it checks the property getter and setter against the field and the
configuration key that supplies the default. A question can name the
class without a test report. For example, “What tells JobRouter whether
to await the value the callback returns?” uses the same checks.

When a report names two Python classes, a conditional question can
point to one of them. For example, “OrderPage wraps my TaxService
during billing and the charge changes. How does TaxService compute
the full amount when I supply a discount coupon?” asks about
TaxService. With local sources the SDK checks the indexed class
and method, the method name and identifiers in the condition and body.
It also checks for a returned field when the question asks about a
repeated request, or a size check for a one-item dictionary.
These clues identify a file to inspect. They cannot establish what
the method returned for a particular input.

“Where does checkout record the invoice currency and where
does the notification queue resume delivery?” asks about two operations.
This check handles plain prose. It skips calls and quoted expressions.
For a question without a report the rankings must agree on the first
two files. The live reply must match the catalog scope and commit. Both files need matching declarations and
support for the two operations. If the same words appear in both files,
a relevant link can distinguish the pair. A suggestion follows the live
ranking. Check the code before inferring a call or its direction.

A problem report can put a third file ahead of an implementation.
For two “where” questions, the words in the report cannot by themselves
confirm the first operation. For example, a report about invoices can
precede questions about rejecting orders and storing receipts.

The SDK can check all three preview rows for a simple report followed
by two “where does” questions with generic subjects such as “the
service” and “it”. Two functions must match the operations in word
order and agree with the names and line ranges in the catalog. Both
bodies must fit in the preview. Each file must rank first on its own
action in the checkout, and the two files must lead together. The SDK
keeps the live order. This check uses the optional Python, TypeScript
or Go parser for a single language and up to 1 MiB of source.

A question can name a Python class for each operation. For example,
“Where does Ticket store the receipt and where does Account load the
balance?” asks about two classes. The SDK can check two methods in the
live preview against the class names, files and line ranges in the catalog.
Both preview hits must appear in both search rankings. A matching
filename alone can miss the second class.

Two classes can share a file. An action on an unrelated class can
bring a second file into the preview. After confirming the live pair,
the client can drop that file if the checkout places both requested
classes in the other file. The parser must verify the declaration and
line range of a direct method on each class. The checkout can supply
that evidence even if the preview omits one class entirely.
An explicit request for callers or a competing directory keeps the pair.

If the names match the actions in order and the preview shows both
implementations in full, the check needs no local read. For a partial
match, the client checks identifiers in a direct method with a condition.
It ranks the files for that action without the class name. The same file
must rank first without a tie. This check uses the optional Python parser
and the 1 MiB limit. The SDK returns the suggestions in preview order.
Read the methods to verify what they do.

A report can also distinguish two classes when a method name says
little about its behavior. For example, “I gave Mailbox a short tuple
and noticed the region had no limit. Where does Ticket decide what to
use for the missing region value?” asks about Ticket. The SDK checks a
direct method in the live preview against the local catalog. A condition
must use a word from the report and the method body must use the object
in the question. For an explicit operation, the SDK checks the guarded
call and its object. Each requested class needs its own matching method.

When a report precedes both questions, a local lookup can suggest
one file that declares both classes. Use a plain statement such as
“A damaged manifest arrived.” The SDK skips unfamiliar openings and
checks each clause for another request. Each class needs a direct method
with a condition. Both method bodies must use the same word from the
report. That word must be absent from both questions and class names.
Each method needs a distinct object from its question. For example,
“check damaged receipts” needs an identifier containing “receipt”.
This check accepts one verb and a simple object with at most one
modifier. The modifier must appear in the report or the source file.
The check skips hyphenated objects and some ambiguous endings such
as “daily”. It uses word patterns and can still mistake an adverb for
an object. The file must rank first locally without a tie. A class
name in a comment cannot establish a match. Verify the suggested
methods before relying on the match.

A question can name a class with just one capital letter alongside
a compound class name. In “Which code in Invoice flags the maximum
price, and where does ChargeLog store the price under the index?”
the index describes the data. A single observation such as “A price on
one line shows up under that line number” can supply context. The Python
source catalog can check for both objects in their own methods. One
method must also use words from the other class name and the report.
Read the code before drawing conclusions about what the application
does or omits.

Two classes in different Python files can explain separate parts of a
report. For example, “The receipt looks wrong. Where does Invoice add
the receipt to the parcel label and where does Parcel display the
formatted address?” The SDK checks both class and method spans against
the checkout. A direct method in each class must use an identifier from
its own question. One method must use a reported value alongside a word
from the other class name. Both details must occur in that method’s
question. Keep the objects short. The check accepts one or two words
per noun group, skips some ambiguous endings and excludes requests for
a specific branch. An explicit decision input must occur in a condition.
For a placement between two values, both must appear in the same
method. Comments, strings and nested functions cannot supply
these identifiers. A direct method can do the work without an `if` statement.
The SDK suggests the two files in question order. Check the methods
before inferring a call between them.

A filename example such as “a filename ending in daily-sales.csv” can
look like a symbol. When a hyphenated example describes the input to
the first operation, the SDK can use the rest of the question if the
caller and target names identify the same pair through a cataloged
call. It still checks other identifiers in the question.
Use `include_links=True` to include calls in the catalog.

`source_paths` lists the required implementation files. It returns `()`
for unsupported file types or missing size information. `with_sources`
returns `None` on a commit mismatch, missing or extra paths, invalid text
or a limit violation. The catalog covers up to 500 files. Source limits
are 256 KiB and 65,536 indexed terms per file, 4 MiB and 524,288 terms
in total, and 65,536 distinct term and identifier hashes.

`with_sources` uses the text supplied by the caller. `defer_sources` calls
the supplied reader when needed. The source index keeps hashes and word
positions in memory and discards the text and questions. Treat the index
as sensitive and discard it with the catalog when access or contents change.

## List declarations across files

Use `await agent.code.files(glob="**", limit=500, include_declarations=True)`
to request declarations in the current code namespace. The glob includes files at
the repository root. Use a narrower glob such as `**/*.py` to limit the listing
to Python files. The default listing contains file metadata only.

Each file's `declarations` list gives the `kind`, `qualified_name`, `name`,
`start_line`, `end_line` and `tier` of each indexed declaration. The kinds are
function, method, fixture, class, struct, interface, enum, type, trait and record.
The tier identifies the source of the line span. An empty list means the index has
no declaration of those kinds for that file. Each span belongs to the file's
`indexed_commit`, which can predate the repository head for an unchanged file.

After an edit, the parser can confirm that the same names and spans still
describe the file. That check covers the complete set of parser declarations.
Calls and inheritance still need separate evidence at the file revision.

Loom omits `declarations` from every file if the listing is truncated, an index
error affects any listed file, or freshness or line spans cannot be confirmed.
The listing must fit the reply budget, a 2 MiB serialized size limit and a total
of 8,192 declaration rows across both tiers before duplicates are combined.
Check that the response is complete and every file has the field before using
the declarations. A filtered listing says nothing about files outside the filter.

To request the same evidence on a file listing, set both
`include_declarations=True` and `include_links=True`. Each file can then
have a `links` list. For example, `[1, 3, 0, "calls"]` means the parser saw
a call from declaration 1 of this file to declaration 0 of file 3.
All positions start at zero and refer to this reply only. The other
kind, `inherits`, points from a derived type to a base type.

Use links as leads. A missing link does not rule out a dependency.
Loom skips test files and uncertain owners. It can omit all links when
the graph is unavailable, the reply would exceed its budget or the
bounded read runs out of time. Declarations can still be available.

By default each link query has 100 ms. The queries share up to 200 ms
from the listing budget. Raising `LOOM_LATENCY_BUDGET_MULTIPLIER` raises
these limits up to 200 ms per query and 400 ms in total. The listing
keeps at least the usual 100 ms allowance for links when little time
remains. A longer budget changes neither the number of reads nor the
checks on their results.

A file can also carry `local_functions`. Its `total` counts nested functions
across this reply. Its `spans` list belongs to this file. Each entry gives
the zero-based enclosing declaration, the relative name and the inclusive
first and last line, counted from one. For example, `[0, "open::readFrame", 8, 13]`
names a helper in the `open` method under declaration 0. Only use a set whose
totals agree and match the number of entries. These spans do not occupy
declaration positions or identify call targets.

## Inspect Python methods in a checkout

If the host already has the source, use `python_edit_excerpt` to inspect up
to 42 source lines, with at most 32 per file. Choose one to three distinct
`(path, start_line)` pairs from `choice.preview["results"]` in rank order
when [`file_selection`](#select-implementation-files-in-a-python-host)
returns a preview. Check the warnings, access and checkout commit
before supplying the corresponding files. The helper works on strings in memory. It cannot
check the revision, read files, run the source or send it anywhere.

```python
from loom.python_excerpt import python_edit_excerpt

hits = [("reader.py", 4), ("codec.py", 1)]
sources = {
    "reader.py": """from codec import decode

class Reader:
    def read(self, data):
        value = decode(data)
        return value.strip()
""",
    "codec.py": "def decode(data):\n    return data.decode()\n",
}
excerpt = python_edit_excerpt("How does Reader.read decode data?", hits, sources)
print(excerpt.context)
for line in excerpt.lines:
    if line.editable:
        print(line.path, line.number, line.method, line.text)
```

Name the class and method when you know them. The helper selects up to
two starting points. A qualified method can appear alongside a module
function that a call or quoted name identifies uniquely. For example,
`discount()-Savings.rate()` names a function and a method.

In plain language, the helper looks for clues such as a hyphenated
label in a string literal or a phrase supported by code and a docstring.
An exact method name on a named class takes priority over those clues.
The helper reads `Game-Region` as one label. Name `Game` separately to
refer to that class. The helper also ranks methods by names, words and hit
locations. If space permits, it can add one helper that the first selected
method appears to call.

For a long method, the helper chooses a window that covers the most
distinct query terms. The display labels each method and marks gaps in its body
with `# ...`. Each line record keeps the one-based number and original
text without the line ending. `editable` suggests implementation lines.
Check the source before editing.

A single call matching a helper declaration hit can shorten the caller
to its signature and call site. Names alone cannot establish a call
relationship. Pass `compress_callers=False` to keep more of the caller.

Pass `compact=True` to omit weak matches for a second method or a called
helper. When you describe a class in prose, the helper can pick a single
method whose docstring agrees with the code. It looks for a repeated term
in the method name and a value the method reads, or a phrase from the
question in an error the method raises. If several methods match, it keeps
the usual ranking.

For a display change, name two fields the string representation reads.
Compact mode can show a unique matching `__str__` method and a helper
it calls directly. An action such as "normalize titles" can also
select a matching import. Check the binding before calling the helper.

When a dispatcher calls several functions in its file, compact mode
can show just the short helper for one field. The field must appear
repeatedly in the question, in an equality check, in the helper name
and in its code or docstring. Pass `compress_callers=False` to keep
the dispatcher alongside that helper when both fit. A phrase like
`preserve labels` or `change the guard` keeps the usual selection.

If the window misses all calls to a helper shown in the same file,
compact mode can show the calls and their guards alongside the matching
lines when both fit.

In a long body, repeated words in the question can narrow the window
around matching identifiers. This can hide useful context, and
reallocating space between methods can yield a longer excerpt. Leave
`compact` off for the usual selection. The `compress_callers` option
works independently.

Supply exactly the named repository-relative `.py` files, each at most
256 KiB in UTF-8, and a question of at most 4,096 characters. The parser
limits each file to 65,536 tokens and each logical line to 1,024 tokens.
Invalid inputs raise `ValueError`. An empty excerpt means no eligible
function with a separate body line fit the limits.

## Read bounded results

The returned JSON contains `op`, `request_id`, `scope` and the server's `data`. Request IDs
come from the SDK transport and identify the call in the server ledger. Preserve source
commits, file and line citations, ambiguity, abstention, elision and graph uncertainty
when answering. Parser-tier edges and lower-bound counts do not establish an exhaustive
call graph; an empty edge list does not prove that no callers exist.

`max_result_chars` / `maxResultChars` defaults to 8000. With code lookup enabled it must
be an integer of at least 256. Both SDKs count UTF-16 code units in the JSON
returned to the model. The examples above raise this limit to 12000.

Code responses remain valid JSON. When needed, the client removes whole bodies from
the end of the list, marking each pointer `elided`, then drops whole rows. When an
oversized search hit leaves room, the client tries to restore named matches and
the top text and vector matches in result order. It skips a body when its
`callees` list names another elided result. A wrapper alone can leave out the
check that decides the result. Missing call annotations can hide that link.

The `client_truncation` block reports `omitted_bodies`, `omitted_rows` by section,
`reason: "max_result_chars"` and `insufficient: true`. These client omissions make the
evidence incomplete even if the preserved server `epistemic` value says `exact`.
Do not infer absence from omitted evidence. Increase the application budget or read the
cited local source when needed.

If uncertainty metadata cannot fit, the result contains no partial `data` and explicitly
reports `metadata_omitted: true` and `insufficient: true`. If the scope and request
metadata also exceed the cap, only that insufficiency block is returned. The client never
slices JSON or silently turns a partial answer into an exact one. Memory-tool result
formatting retains its existing behavior.

The SDK examples demonstrate the dispatcher without an agent model:
[Python](../../sdk/python/examples/code_lookup.py) and
[TypeScript](../../sdk/typescript/examples/code-lookup/index.mjs). Supplying definitions
to a model still requires the application's ordinary tool loop. These helpers exercise
code lookup; they do not establish memory, imported coverage or test-gate effectiveness.
