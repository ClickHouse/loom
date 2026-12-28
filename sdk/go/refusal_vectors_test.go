package loom

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"io/fs"
	"net/http"
	"net/http/httptest"
	"os"
	"reflect"
	"strings"
	"testing"
)

type refusalVector struct {
	Name   string          `json:"name"`
	Kind   string          `json:"kind"`
	Status int             `json:"status"`
	Body   json.RawMessage `json:"body"`
	Expect struct {
		Class       string   `json:"class"`
		Reason      string   `json:"reason"`
		Code        string   `json:"code"`
		ConsentLink string   `json:"consent_link"`
		Namespaces  []string `json:"namespaces"`
		Terminal    bool     `json:"terminal"`
	} `json:"expect"`
}

// refusalVectors are the file's vectors of kind, read from the Loom repository.
func refusalVectors(t *testing.T, kind string) []refusalVector {
	t.Helper()
	raw, err := os.ReadFile("../testdata/refusal_vectors.json")
	if errors.Is(err, fs.ErrNotExist) {
		t.Skip("the refusal vectors live in the Loom repository, outside this module")
	}
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Description string          `json:"description"`
		Vectors     []refusalVector `json:"vectors"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatalf("the vector file: %v", err)
	}
	if file.Description == "" {
		t.Fatal("the vector file holds no description")
	}
	var out []refusalVector
	for _, vector := range file.Vectors {
		if vector.Kind == kind {
			out = append(out, vector)
		}
	}
	if len(out) == 0 {
		t.Fatalf("the vector file holds no %s vector", kind)
	}
	return out
}

// TestRefusalVectorsEachAnswerTakesItsClass holds the mapping to the shared vectors: the
// reason's class under its code, the reason, and the carried values.
func TestRefusalVectorsEachAnswerTakesItsClass(t *testing.T) {
	for _, vector := range refusalVectors(t, "http") {
		e := errorFromResponse("memory.set", vector.Status, vector.Body, "rid", "")
		want := vector.Expect
		got := []any{e.Class, e.Reason, e.Code, e.Status, e.ConsentLink()}
		if !reflect.DeepEqual(got, []any{want.Class, want.Reason, want.Code, vector.Status, want.ConsentLink}) {
			t.Errorf("%s: got class, reason, code, status, link %v", vector.Name, got)
		}
		if names := e.Namespaces(); len(names) != len(want.Namespaces) ||
			len(names) > 0 && !reflect.DeepEqual(names, want.Namespaces) {
			t.Errorf("%s: namespaces %v, want %v", vector.Name, names, want.Namespaces)
		}
		if e.authTerminal != want.Terminal {
			t.Errorf("%s: terminal %v, want %v", vector.Name, e.authTerminal, want.Terminal)
		}
		if want.ConsentLink == "" {
			continue
		}
		encoded, err := json.Marshal(e)
		if err != nil {
			t.Fatal(err)
		}
		for _, shown := range []string{e.Error(), fmt.Sprintf("%v %+v %#v", e, e, e), string(encoded)} {
			if strings.Contains(shown, want.ConsentLink) {
				t.Errorf("%s: %q holds the consent link", vector.Name, shown)
			}
		}
		if shown := fmt.Sprintf("%#v", e); !strings.HasPrefix(shown, "&loom.Error{") || !strings.Contains(shown, "<redacted>") {
			t.Errorf("%s: %%#v reads %q", vector.Name, shown)
		}
	}
	body := []byte(`{"detail":{"code":"AUTH_INSUFFICIENT","reason":"delegation_required"}}`)
	other := errorFromResponse("memory.set", 403, body, "rid", "")
	if other.Class != "" || other.Reason != "delegation_required" || other.authTerminal {
		t.Errorf("a reason under another code took its class: %+v", other)
	}
	if authRefusalOf(body).consent() {
		t.Error("a reason under another code ends a 401 that a fresh token can pass")
	}
}

// TestRefusalVectorsTerminal401IsSentOnce: a stored sign-in neither refreshes its token
// nor resends the call for a 401 only the person's consent clears.
func TestRefusalVectorsTerminal401IsSentOnce(t *testing.T) {
	var vector refusalVector
	for _, v := range refusalVectors(t, "http") {
		if v.Expect.Terminal {
			vector = v
		}
	}
	path := credentialHome(t)
	var calls, refreshes int
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/.well-known/oauth-authorization-server":
			serveDiscovery(w, r)
		case "/oauth/token":
			refreshes++
			serveRefresh(t, w, r)
		default:
			calls++
			_, _ = io.Copy(io.Discard, r.Body)
			w.WriteHeader(vector.Status)
			_, _ = w.Write(vector.Body)
		}
	}))
	defer server.Close()
	saveTestSession(t, path, server.URL, 3600)
	_, err := New(Config{Profile: "work"}).Set(context.Background(), "key", "value", nil)
	var refused *Error
	if !errors.As(err, &refused) || refused.Class != ClassDelegationRequired {
		t.Fatalf("got %v, want the delegation refusal", err)
	}
	if refused.ConsentLink() != vector.Expect.ConsentLink || strings.Contains(err.Error(), refused.ConsentLink()) {
		t.Errorf("consent link %q, message %q", refused.ConsentLink(), err)
	}
	if calls != 1 || refreshes != 0 {
		t.Errorf("%d calls and %d refreshes, want 1 and 0", calls, refreshes)
	}
}
