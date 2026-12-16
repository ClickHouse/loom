package loom

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync/atomic"
	"testing"
)

// addressParts are the made-up user information, query and fragment the test addresses carry.
var addressParts = []string{"ci:", "ci@", "made-up", "key=word", "#frag"}

// addressPartIn returns the first of addressParts and extra that text holds, or "".
func addressPartIn(text string, extra ...string) string {
	for _, part := range append(append([]string{}, addressParts...), extra...) {
		if strings.Contains(text, part) {
			return part
		}
	}
	return ""
}

// assertNoAddressPart walks err's chain and fails when the text of an error in it, the
// Message of an *Error or the URL of a *url.Error holds one of addressParts or extra.
func assertNoAddressPart(t *testing.T, err error, extra ...string) {
	t.Helper()
	var walk func(error)
	walk = func(err error) {
		if err == nil {
			return
		}
		texts := []string{err.Error()}
		switch e := err.(type) {
		case *Error:
			texts = append(texts, e.Message)
		case *url.Error:
			texts = append(texts, e.URL)
		}
		for _, text := range texts {
			if part := addressPartIn(text, extra...); part != "" {
				t.Errorf("%T holds %q: %s", err, part, text)
			}
		}
		switch e := err.(type) {
		case interface{ Unwrap() error }:
			walk(e.Unwrap())
		case interface{ Unwrap() []error }:
			for _, inner := range e.Unwrap() {
				walk(inner)
			}
		}
	}
	walk(err)
}

// deadHost returns the host and port of a closed listener: a dial to it is refused.
func deadHost(t *testing.T) string {
	t.Helper()
	listener, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	host := listener.Addr().String()
	if err := listener.Close(); err != nil {
		t.Fatal(err)
	}
	return host
}

// directHTTPClient dials the request's host itself, whatever proxy the environment names.
func directHTTPClient(t *testing.T) *http.Client {
	t.Helper()
	transport := http.DefaultTransport.(*http.Transport).Clone()
	transport.Proxy = nil
	t.Cleanup(transport.CloseIdleConnections)
	return &http.Client{Transport: transport}
}

// addressClient is a client on baseURL that makes one attempt per call through h.
func addressClient(baseURL string, h *http.Client) *Client {
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	return New(Config{BaseURL: baseURL, APIKey: "tok", Org: "acme", Namespace: "support", HTTPClient: h, Retry: &retry})
}

type timeoutCause struct{}

func (timeoutCause) Error() string { return "no answer in time" }
func (timeoutCause) Timeout() bool { return true }

func TestAnUnansweredCallNamesItsServerByHostAndPath(t *testing.T) {
	host := deadHost(t)
	for i, tc := range []struct{ baseURL, shown string }{
		{"http://ci:made-up@" + host, "http://" + host + "/v1/memory.get"},
		{"http://made-up@" + host, "http://" + host + "/v1/memory.get"},
		{"http://" + host + "/base?key=word", "http://" + host + "/base"},
		{"http://" + host + "/base#frag", "http://" + host + "/base"},
		{"http://ci:made-up@" + host + "/base?key=word#frag", "http://" + host + "/base"},
	} {
		_, err := addressClient(tc.baseURL, directHTTPClient(t)).Get(context.Background(), "release_window")
		var e *Error
		if !errors.As(err, &e) || e.Op != "memory.get" || e.Status != 0 || e.Code != "NETWORK" || !e.Retryable {
			t.Errorf("row %d: error = %#v", i, err)
			continue
		}
		var dial *net.OpError
		if !errors.As(err, &dial) || dial.Op != "dial" {
			t.Errorf("row %d: no failed dial under %v", i, err)
		}
		var request *url.Error
		if !errors.As(err, &request) || request.Op != "Post" || request.URL != tc.shown {
			t.Errorf("row %d: request error = %#v, want Post on %s", i, request, tc.shown)
		} else if e.Message != request.Error() {
			t.Errorf("row %d: Message = %q, want %q", i, e.Message, request.Error())
		}
		assertNoAddressPart(t, err)
	}
}

func TestAnUnansweredFileCallNamesItsServerWithoutTheQuery(t *testing.T) {
	host := deadHost(t)
	client := addressClient("http://ci:made-up@"+host, directHTTPClient(t))
	raw, err := client.Knowledge.DownloadBytes(context.Background(), "s3://bucket/doc")
	if raw != nil {
		t.Errorf("download returned %q", raw)
	}
	var e *Error
	if !errors.As(err, &e) || e.Op != "knowledge.download" || e.Status != 0 || e.Code != "NETWORK" {
		t.Fatalf("error = %#v", err)
	}
	var request *url.Error
	if shown := "http://" + host + "/v1/knowledge.download"; !errors.As(err, &request) || request.Op != "Get" || request.URL != shown {
		t.Errorf("request error = %#v, want Get on %s", request, shown)
	} else if e.Message != request.Error() {
		t.Errorf("Message = %q, want %q", e.Message, request.Error())
	}
	assertNoAddressPart(t, err, "source_uri")
}

func TestACallOnAnAddressThatIsNoHTTPURLWithAHostFailsBeforeARequestIsSent(t *testing.T) {
	const refusal = "loom: Config.BaseURL (or LOOM_BASE_URL) must be an http(s) URL with a host"
	var sent atomic.Int32
	h := &http.Client{Transport: retryRoundTripper(func(*http.Request) (*http.Response, error) {
		sent.Add(1)
		return nil, errors.New("no answer")
	})}
	ctx := context.Background()
	for i, baseURL := range []string{
		"http://ci:made-up@loom.example:port",
		"http://ci:made/up@loom.example",
		"http://ci:made%zzup@loom.example",
		"http://ci:made-up@loom.example/a\nb",
		"ci:made-up@loom.example",
		"ftp://ci:made-up@loom.example/base?key=word#frag",
		"loom.example/base?key=word#frag",
		"localhost:7777",
		"http://",
	} {
		client := addressClient(baseURL, h)
		calls := []struct {
			op   string
			call func() error
		}{
			{"memory.get", func() error {
				_, err := client.Get(ctx, "release_window")
				return err
			}},
			{"knowledge.download", func() error {
				_, err := client.Knowledge.DownloadBytes(ctx, "s3://bucket/doc")
				return err
			}},
		}
		for _, c := range calls {
			sent.Store(0)
			err := c.call()
			if err == nil || err.Error() != c.op+": "+refusal {
				t.Errorf("row %d %s: error = %v", i, c.op, err)
			}
			var request *url.Error
			var e *Error
			if errors.As(err, &request) || errors.As(err, &e) {
				t.Errorf("row %d %s: the chain holds %T or %T", i, c.op, request, e)
			}
			if n := sent.Load(); n != 0 {
				t.Errorf("row %d %s: the HTTP client was called %d times", i, c.op, n)
			}
			assertNoAddressPart(t, err, "source_uri")
		}
	}

	// A declaration without a store is refused first.
	retry := DefaultRetryPolicy()
	retry.MaxAttempts = 1
	declared := New(Config{
		BaseURL: "ftp://ci:made-up@loom.example/base?key=word#frag", APIKey: "tok", Org: "acme", Namespace: "support",
		HTTPClient: h, Retry: &retry, DeclareSessionProtection: true,
	})
	if _, err := declared.Get(ctx, "release_window"); !errors.Is(err, errDeclareNeedsStore) {
		t.Errorf("declaration without a store: error = %v", err)
	}
}

func TestASessionRenewalCauseNamesItsAddressByHostAndPath(t *testing.T) {
	const address, shown = "http://ci:made-up@loom.example/oauth/token?key=word#frag", "http://loom.example/oauth/token"
	for i, cause := range []error{errors.New("connection refused"), timeoutCause{}} {
		got := credentialRequestCause(&url.Error{Op: "Post", URL: address, Err: cause})
		var request *url.Error
		if !errors.As(got, &request) || request.Op != "Post" || request.Err != cause || request.URL != shown {
			t.Errorf("row %d: request error = %#v, want Post on %s over the same cause", i, request, shown)
		}
		if timedOut := i == 1; errors.Is(got, context.DeadlineExceeded) != timedOut {
			t.Errorf("row %d: matches context.DeadlineExceeded = %t", i, !timedOut)
		}
		assertNoAddressPart(t, got)
	}
}

func TestAClientOnAnAddressWithUserInfoSendsItsCalls(t *testing.T) {
	credentialHome(t)
	srv, rec := fakeServer(t, 200, `{"found":false,"memory_id":"","value":null,"memory_type":null,"version":null}`, nil)
	address := "http://ci:made-up@" + strings.TrimPrefix(srv.URL, "http://")
	for _, tc := range []struct{ key, authorization string }{
		{"tok", "Bearer tok"},
		{"", "Basic Y2k6bWFkZS11cA=="},
	} {
		client := New(Config{BaseURL: address, APIKey: tc.key, Org: "acme", Namespace: "support"})
		if _, err := client.Get(context.Background(), "release_window"); err != nil {
			t.Fatalf("key %q: %v", tc.key, err)
		}
		if rec.method != http.MethodPost || rec.path != "/v1/memory.get" || rec.header.Get("Authorization") != tc.authorization {
			t.Errorf("key %q: the server saw %s %s with Authorization %q", tc.key, rec.method, rec.path, rec.header.Get("Authorization"))
		}
	}
}

func TestTheStringFormOfAClientHoldsNoPartOfItsAddress(t *testing.T) {
	c := addressClient("http://ci:made-up@loom.example/base?key=word#frag", nil)
	if part := addressPartIn(fmt.Sprintf("%v %+v %#v", c, c, c)); part != "" {
		t.Errorf("the string form of a client holds %q", part)
	}
}

func TestARejectedRedirectNamesNoQueryOrFragmentOfItsLocation(t *testing.T) {
	for i, tc := range []struct{ location, shown string }{
		{"/next?key=word#frag", "<server-url>"},
		{"http://other.example/next?key=word#frag", "http://other.example/next"},
	} {
		server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Location", tc.location)
			w.WriteHeader(http.StatusTemporaryRedirect)
		}))
		rejected := errors.New("redirect refused")
		h := directHTTPClient(t)
		h.CheckRedirect = func(*http.Request, []*http.Request) error { return rejected }
		_, err := addressClient(server.URL, h).Get(context.Background(), "release_window")
		server.Close()
		var e *Error
		if !errors.As(err, &e) || e.Code != "NETWORK" || e.Retryable || !errors.Is(err, rejected) {
			t.Errorf("row %d: error = %#v", i, err)
			continue
		}
		var request *url.Error
		if !errors.As(err, &request) || request.Op != "Post" || request.URL != tc.shown {
			t.Errorf("row %d: request error = %#v, want Post on %s", i, request, tc.shown)
		} else if e.Message != request.Error() {
			t.Errorf("row %d: Message = %q, want %q", i, e.Message, request.Error())
		}
		assertNoAddressPart(t, err)
	}
}
