package loom

import (
	"context"
	"net/http"
	"testing"
)

func TestContextPackSendsQueryAndOptionsWithClientIdentity(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"rendered":"deploy checklist","token_budget":800}`, nil)
	out, err := newClient(srv).Context.Pack(context.Background(), "how to deploy", WithPackTokenBudget(800))
	if err != nil || out.Rendered != "deploy checklist" {
		t.Fatalf("Pack = (%v, %v)", out, err)
	}
	if rec.path != "/v1/context.pack" || rec.header.Get("Authorization") != "Bearer tok" {
		t.Fatalf("Pack path = %q, headers = %v", rec.path, rec.header)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "support", "agent": "assistant",
		"query": "how to deploy", "token_budget": float64(800),
	})
}

func TestWorkingMemoryGetUsesDefaultBlockWhenOmitted(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"found":true,"block_key":"scratchpad","content":"check logs"}`, nil)
	out, err := newClient(srv).WorkingMemory.Get(context.Background())
	if err != nil || !out.Found || out.Content == nil || *out.Content != "check logs" {
		t.Fatalf("Get = (%v, %v)", out, err)
	}
	assertBody(t, rec, map[string]any{"org": "acme", "namespace": "support", "agent": "assistant"})
}

func TestKnowledgeAddUsesTypedInputWithoutMutatingIt(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"doc_id":"d1"}`, nil)
	c := newClient(srv)
	in := KnowledgeAddInput{
		Namespace: "ops",
		SourceURI: "https://example.com/runbook",
		Content:   "deploy checklist",
		Tags:      Ptr([]string{}),
	}
	out, err := c.Knowledge.Add(context.Background(), in)
	if err != nil || out.DocID != "d1" {
		t.Fatalf("Add = (%v, %v)", out, err)
	}
	if rec.path != "/v1/knowledge.add" || in.Org != "" || in.Agent != nil {
		t.Fatalf("Add path = %q, original input = %+v", rec.path, in)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "ops", "agent": "assistant",
		"source_uri": "https://example.com/runbook", "content": "deploy checklist", "tags": []any{},
	})
}

func TestKnowledgeSearchDoesNotSendUnsupportedAgentOrLoseExplicitNull(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"results":[]}`, nil)
	_, err := newClient(srv).Knowledge.Search(context.Background(), "deploy",
		WithInput(KnowledgeSearchInput{SinceSeconds: Null[int64]()}), WithKnowledgeSearchTopK(4))
	if err != nil {
		t.Fatal(err)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "support", "query": "deploy",
		"since_seconds": nil, "top_k": float64(4),
	})
}

func TestGeneratedMethodPreservesExplicitFalseAndNamespaceOverride(t *testing.T) {
	srv, rec := fakeServer(t, http.StatusOK, `{"found":false}`, nil)
	_, err := newClient(srv).Knowledge.Get(context.Background(), "https://example.com/runbook",
		WithInput(KnowledgeGetInput{Namespace: "ops", IncludeSuperseded: Ptr(false)}))
	if err != nil {
		t.Fatal(err)
	}
	assertBody(t, rec, map[string]any{
		"org": "acme", "namespace": "ops", "source_uri": "https://example.com/runbook",
		"include_superseded": false,
	})
}
