package loom

import (
	"context"
	"errors"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"testing"
	"time"
)

// labelServer is a fake Loom answering ops.capabilities with writeLabels ("" sends no
// such key) and every other operation with a stored memory, keeping each request's op.
type labelServer struct {
	mu          sync.Mutex
	writeLabels string
	seen        []string
}

func (s *labelServer) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	op := strings.TrimPrefix(r.URL.Path, "/v1/")
	s.mu.Lock()
	s.seen = append(s.seen, op)
	labels := s.writeLabels
	s.mu.Unlock()
	if op == "ops.capabilities" {
		if labels == "" {
			_, _ = w.Write([]byte(`{"ops":[]}`))
			return
		}
		_, _ = w.Write([]byte(`{"ops":[],"write_labels":"` + labels + `"}`))
		return
	}
	_, _ = w.Write([]byte(`{"memory_key":"k","memory_id":"m","version":1}`))
}

func (s *labelServer) ops() []string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return append([]string(nil), s.seen...)
}

func labelClient(t *testing.T, s *labelServer, require bool) *Client {
	t.Helper()
	srv := httptest.NewServer(s)
	t.Cleanup(srv.Close)
	return New(Config{BaseURL: srv.URL, APIKey: "k", Retry: fastRetry(), DisablePacing: true, RequireWriteLabels: require})
}

func TestRequireWriteLabelsRefusesAWriteUnsentWhileNotEnforced(t *testing.T) {
	for _, answer := range []string{"pending", "", "unknown"} {
		s := &labelServer{writeLabels: answer}
		_, err := labelClient(t, s, true).Set(context.Background(), "k", "v", nil)
		var e *Error
		if !errors.As(err, &e) {
			t.Fatalf("%q: want *Error, got %v", answer, err)
		}
		if e.Code != CodeNotApplied || !reflect.DeepEqual(e.Fields(), []string{"write_labels"}) || e.Stored() ||
			!e.Retryable || e.Category != CategoryDependency || e.Error() != "memory.set: "+writeLabelsPendingText {
			t.Fatalf("%q: wrong error %#v %v", answer, e, e.Fields())
		}
		if got := s.ops(); !reflect.DeepEqual(got, []string{"ops.capabilities"}) {
			t.Fatalf("%q: the write was sent: %v", answer, got)
		}
	}
}

func TestRequireWriteLabelsSendsEveryWriteAfterOneEnforcedRead(t *testing.T) {
	s := &labelServer{writeLabels: "enforced"}
	c := labelClient(t, s, true)
	for i := 0; i < 2; i++ {
		if _, err := c.Set(context.Background(), "k", "v", nil); err != nil {
			t.Fatal(err)
		}
	}
	// A client bound to a run shares the reading.
	if _, err := c.WithRun("run-1").Set(context.Background(), "k", "v", nil); err != nil {
		t.Fatal(err)
	}
	want := []string{"ops.capabilities", "memory.set", "memory.set", "memory.set"}
	if got := s.ops(); !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestRequireWriteLabelsReadsAPendingAnswerAgainOnceItLapses(t *testing.T) {
	s := &labelServer{writeLabels: "pending"}
	c := labelClient(t, s, true)
	now := time.Unix(1_000_000, 0)
	c.now = func() time.Time { return now }
	for i := 0; i < 2; i++ {
		if _, err := c.Set(context.Background(), "k", "v", nil); err == nil {
			t.Fatal("a pending server was sent a write")
		}
	}
	now = now.Add(WriteLabelsPendingFor)
	s.mu.Lock()
	s.writeLabels = "enforced"
	s.mu.Unlock()
	if _, err := c.Set(context.Background(), "k", "v", nil); err != nil {
		t.Fatal(err)
	}
	want := []string{"ops.capabilities", "ops.capabilities", "memory.set"}
	if got := s.ops(); !reflect.DeepEqual(got, want) {
		t.Fatalf("got %v, want %v", got, want)
	}
}

func TestRequireWriteLabelsReadsNothingWithoutTheOptionOrForAnotherOp(t *testing.T) {
	s := &labelServer{writeLabels: "pending"}
	if _, err := labelClient(t, s, false).Set(context.Background(), "k", "v", nil); err != nil {
		t.Fatal(err)
	}
	if _, err := labelClient(t, s, true).Get(context.Background(), "k"); err != nil {
		t.Fatal(err)
	}
	if got := s.ops(); !reflect.DeepEqual(got, []string{"memory.set", "memory.get"}) {
		t.Fatalf("got %v", got)
	}
	want := map[string]bool{
		"knowledge.bulk_add":     true,
		"knowledge.upsert":       true,
		"memory.bulk_set":        true,
		"memory.import":          true,
		"memory.pin":             true,
		"memory.set":             true,
		"working_memory.append":  true,
		"working_memory.replace": true,
		"working_memory.set":     true,
	}
	if !reflect.DeepEqual(storesContentOperations, want) {
		t.Fatalf("storesContentOperations = %v", storesContentOperations)
	}
}
