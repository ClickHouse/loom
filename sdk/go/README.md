# Loom Go client

The Go client for [ClickHouse Loom](https://loom.clickhouse.com/docs) uses only
the standard library. Every operation takes a `context.Context` first.

```bash
go get github.com/ClickHouse/loom/sdk/go
```

The [Go SDK guide](https://loom.clickhouse.com/docs/reference/go-sdk) covers
configuration, team access, and error handling.

## Example

Against a
[single-user install](https://loom.clickhouse.com/docs/getting-started/quickstart)
on this machine (`http://localhost:7777`, org `dev`, namespace `local`, no token):

```go
package main

import (
	"context"
	"fmt"
	"log"

	loom "github.com/ClickHouse/loom/sdk/go"
)

func main() {
	ctx := context.Background()
	c := loom.New(loom.Config{BaseURL: "http://localhost:7777", Org: "dev", Namespace: "local", Agent: "assistant"})
	if _, err := c.Set(ctx, "deploy_window", "Deploys run Tue and Thu only.", nil); err != nil {
		log.Fatal(err)
	}
	m, err := c.Get(ctx, "deploy_window")
	if err != nil {
		log.Fatal(err)
	}
	fmt.Println(m.Found, string(m.Value)) // true "Deploys run Tue and Thu only."
}
```

## List code repositories

Run the [repository inventory example](examples/listrepos/main.go) from this
source checkout against a Loom server with code indexing configured. Set
`LOOM_BASE_URL` and `LOOM_API_KEY` for that server, and `LOOM_ORG` if you need to
select an organization explicitly.

```bash
cd sdk/go
go run ./examples/listrepos
go run ./examples/listrepos -repo owner/name
```

The example prints the repository, branch, and namespace for each visible
entry. Call `client.Code.Repos(ctx)` to list all visible repositories, or
`client.Code.Repos(ctx, loom.WithRepo("owner/name"))` to filter by repository.
Both forms use the SDK's root package.

## Grouped operations

In this source checkout, the client exposes the operation registry as typed
methods. The first segment of an operation name selects the service:
`context.pack` is `client.Context.Pack`, and `knowledge.source.list` is
`client.Knowledge.SourceList`. `search.query` is `client.LoomSearch.Query`.
See the [generated client](client.gen.go) for every method and
[its input and output types](wire/models.gen.go) for the request and response
fields. Import `github.com/ClickHouse/loom/sdk/go` to use the methods and types.

| What the operation needs | Example                                                                            |
| ------------------------ | ---------------------------------------------------------------------------------- |
| Client identity only     | `client.Code.Repos(ctx)`                                                           |
| One value                | `client.Context.Pack(ctx, "What should I check before deploying?")`                |
| Several required fields  | `client.Knowledge.Add(ctx, loom.KnowledgeAddInput{SourceURI: uri, Content: text})` |

Set `Org`, `Namespace`, and `Agent` in `loom.Config`. Grouped methods use
these values when the operation accepts them and the input does not supply
an override. For optional fields, pass a helper such as
`loom.WithPackTokenBudget(800)` or `loom.WithInput(loom.ContextPackInput{Mode: loom.Ptr("debug")})`.
`loom.Ptr(false)` sends `false`; an unset field lets the server apply its default.
For optional nullable fields, use `loom.Some(value)` or `loom.Null[T]()`.

The [runbook example](examples/runbook/main.go) writes a knowledge document,
updates a working memory block, and builds a context pack. Set `LOOM_BASE_URL`,
`LOOM_API_KEY`, `LOOM_ORG`, and `LOOM_NAMESPACE` for a test namespace where the
token has the writer role, then run:

```bash
cd sdk/go
go run ./examples/runbook
```

## Tests

```bash
cd sdk/go && go test ./...
```

The tests run against a local fake server and need no running Loom.
