# Find a person's words outside the sources a preview reads

A person erasure's preview finds the person in meetings, chats, issues and change
history, and in the documents and memories built from them. A wiki page, an uploaded
note or a memory an agent wrote that names them is found by searching for the forms
they are written by. This guide runs that search with the `loom` CLI and adds what it
finds to the preview, so the erasure erases it too.

You need the `loom` CLI signed in to the server with the token you preview with, and
`jq`. The search reads only what that token may read.

## Preview and save

```bash
loom erasure speaker preview --namespace eng --email ana@acme.com --save ana.json
```

The preview ends with the forms a text may name the person by and the search for them,
under "Search for rows this preview cannot find:". On the dashboard, **Copy search
commands** on the preview copies the same script; where the browser refuses the
clipboard, the script is shown selected.

## Run the search

Save the script as `search.sh` and run it with `sh search.sh`. For the email
`ana@acme.com` and the name `Ana Ruiz` it reads:

```sh
#!/bin/sh
# The identifier search: every answer is appended to rows.json, the file
# `loom erasure speaker preview --add-rows rows.json` and the dashboard read.
# A form, a namespace and a cursor go to `loom call` as JSON (name:=...): a
# text sent as name=TEXT that starts with @ would be read as a file name.
# The namespaces are held one JSON string a line, split on lines alone and
# never expanded as file names, so a name with a space or a * stays one name.
set -euf
IFS='
'
out=rows.json
err=$(mktemp)
trap 'rm -f "$err"' EXIT
namespaces=''
cursor=null
while :; do
  if [ "$cursor" != null ]; then
    page=$(loom call namespace.list limit:=2000 cursor:="$cursor")
  elif ! page=$(loom call namespace.list limit:=2000 2>"$err"); then
    # Listing the org takes an org admin: refused for that, search the namespaces
    # you hold a role in; any other failure stops the search with its error.
    grep -qF '[AUTH_INSUFFICIENT]' "$err" || { cat "$err" >&2; exit 1; }
    echo 'Searching the namespaces you hold a role in.' >&2
    page=$(loom call namespace.list_mine)
    namespaces=$(printf '%s' "$page" | jq -c '.rows[] | select(.status == "active") | .namespace')
    break
  fi
  namespaces="$namespaces
$(printf '%s' "$page" | jq -c '.rows[].namespace')"
  cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
  [ "$cursor" != null ] || break
done

search() {
  form=$(printf '%s' "$1" | jq -Rs .)
  for ns in $namespaces; do
    cursor=null
    while :; do
      if [ "$cursor" != null ]; then
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \
          ignore_case:=true limit:=1000 cursor:="$cursor")
      else
        page=$(loom call knowledge.grep pattern:="$form" namespace:="$ns" \
          ignore_case:=true limit:=1000)
      fi
      printf '%s\n' "$page" >> "$out"
      cursor=$(printf '%s' "$page" | jq -c '.next_cursor')
      [ "$cursor" != null ] || break
    done
    offset=0
    while :; do
      page=$(loom call memory.list namespace:="$ns" agent='*' user_id='*' session_id='*' \
        contains:="$form" offset:="$offset")
      printf '%s\n' "$page" >> "$out"
      [ "$(printf '%s' "$page" | jq -r '.truncated')" = true ] || break
      offset=$((offset + $(printf '%s' "$page" | jq -r '.rows_read')))
    done
  done
}

search 'ana@acme.com'
search 'Ana Ruiz'
```

It lists every namespace of the org you can read, 2,000 a page, following
`next_cursor`. Listing the org takes an org admin: for anyone else that call is refused
`AUTH_INSUFFICIENT`, and the script searches the namespaces you hold a role in
(`namespace.list_mine`) instead. Any other failure stops the script with its error, so
an outage never narrows an org admin's search without saying so. Then, for each form and
each namespace:

- `knowledge.grep` matches the form in any case, 1,000 lines a call, and follows
  `next_cursor` until the last page;
- `memory.list` with `contains` reads every agent, user and session, and advances
  `offset` by `rows_read` until `truncated` is false, so a page whose rows were all
  filtered out does not end the loop.

Each answer is appended to `rows.json` unchanged. A form is quoted as one shell word, so
a name with a quote or a space is searched as written, and it goes to `loom call` as a
JSON string (`pattern:=`, `contains:=`): a mention such as `@Ana Ruiz` sent as
`pattern=@Ana Ruiz` would be read as the file `Ana Ruiz`. A namespace goes as a JSON
string too (`namespace:=`): the script keeps the namespaces one a line and splits them on
lines alone, with file name expansion off (`set -f`), so a namespace whose name holds a
space or a `*` is searched as one name. A form that holds a control or format character,
which a chat display name may, is left out of the script, so the script prints as it
runs.

## Add the rows

```bash
loom erasure speaker preview --from-preview ana.json --add-rows rows.json --save ana.json
```

On the dashboard, **Add rows found by search** on the preview takes the same file. Loom
reads each document and memory again and lists it with the lines that name the person
now and what an erasure does with it: erased whole, only the person's units removed, a
repository's document kept at its current text with the versions below it purged, or
left. A key you cannot read or that does not exist is answered "not found, or not
readable by you", as is a derived row stored apart from its namespace's own rows (one
written from reads of other namespaces), which an erasure reaches through the sources it
was derived from; a row whose current text names the person on no line is not added. A
file that holds no search answer is refused before anything is sent.

Leave out a row that is not about the person with `--skip-document NS/ADDRESS` or
`--skip-document NS/MEMORY_ID` as its line ends, or its checkbox on the dashboard. A
memory is listed under the namespace that holds it, and a token that names no added row
is refused with nothing saved. A row covered by the preview's selection goes or stays
with its document: the token leaves that document out of the selection too, and the
dashboard shows no checkbox on such a row, so leave the document out of the preview's
own list there. Then erase as for any person erasure:

```bash
loom erasure speaker erase --preview-file ana.json --reference PRIV-4411 --confirm erase
```

A repository's document keeps its current text, since its repository writes it again:
edit the file, then follow up from the erasure's **Preview again** within 89 days of its
request, or later with `--from-preview` from a preview file kept with `--keep-preview`.

How the rows are matched, recorded and erased:
[rows added from the identifier search](../architecture/speaker-erasure.md#rows-added-from-the-identifier-search).
