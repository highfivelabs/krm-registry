// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// requestServer serves the handler with an in-memory store and a fake
// Turnstile that accepts the token "ok" from registry.highfivelabs.dev.
func requestServer(t *testing.T) (*httptest.Server, *requests) {
	t.Helper()
	q := &requests{
		siteKey: "site-key",
		salt:    []byte("0123456789abcdef"),
		hosts:   map[string]bool{"registry.highfivelabs.dev": true},
		store:   newMemStore(),
		limit:   newLimiter(),
	}
	q.verify = func(_ context.Context, token, _ string) (turnstileResult, error) {
		switch token {
		case "ok":
			return turnstileResult{Success: true, Hostname: "registry.highfivelabs.dev", Action: requestAction}, nil
		case "other-host":
			return turnstileResult{Success: true, Hostname: "evil.example", Action: requestAction}, nil
		case "other-action":
			return turnstileResult{Success: true, Hostname: "registry.highfivelabs.dev", Action: "login"}, nil
		}
		return turnstileResult{ErrorCodes: []string{"invalid-input-response"}}, nil
	}
	reg := &registry{src: newSource(site, "", 0), requests: q}
	srv := httptest.NewServer(reg.httpHandler())
	t.Cleanup(srv.Close)
	return srv, q
}

func post(t *testing.T, srv *httptest.Server, xff, provider, token string) (int, map[string]any) {
	t.Helper()
	b, _ := json.Marshal(map[string]string{"provider": provider, "token": token})
	req, _ := http.NewRequest(http.MethodPost, srv.URL+"/api/provider-requests", strings.NewReader(string(b)))
	req.Header.Set("Content-Type", "application/json")
	if xff != "" {
		req.Header.Set("X-Forwarded-For", xff)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var out map[string]any
	json.NewDecoder(resp.Body).Decode(&out)
	return resp.StatusCode, out
}

func TestProviderRequestCounts(t *testing.T) {
	srv, _ := requestServer(t)
	// Two visitors (by the load balancer's client entry), one repeat.
	code, out := post(t, srv, "1.1.1.1, 35.0.0.1", "hetznercloud/hcloud", "ok")
	eq(t, "first", code, http.StatusOK)
	eq(t, "first count", out["count"], any(1.0))
	eq(t, "first added", out["added"], any(true))
	_, out = post(t, srv, "spoofed, 1.1.1.1, 35.0.0.1", "HetznerCloud/hcloud", "ok")
	eq(t, "repeat (same client, spoofed prefix, other case) count", out["count"], any(1.0))
	eq(t, "repeat added", out["added"], any(false))
	_, out = post(t, srv, "2.2.2.2, 35.0.0.1", "hetznercloud/hcloud", "ok")
	eq(t, "second visitor count", out["count"], any(2.0))
	// The same visitor may ask for another provider.
	_, out = post(t, srv, "1.1.1.1, 35.0.0.1", "vercel/vercel", "ok")
	eq(t, "other provider", out["added"], any(true))

	resp, err := http.Get(srv.URL + "/api/provider-requests")
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	var got struct {
		Enabled bool
		SiteKey string
		Counts  map[string]int
	}
	json.NewDecoder(resp.Body).Decode(&got)
	eq(t, "enabled", got.Enabled, true)
	eq(t, "siteKey", got.SiteKey, "site-key")
	eq(t, "hcloud", got.Counts["hetznercloud/hcloud"], 2)
	eq(t, "vercel", got.Counts["vercel/vercel"], 1)
}

func TestProviderRequestRefusals(t *testing.T) {
	srv, _ := requestServer(t)
	for _, c := range []struct {
		name, provider, token string
		code                  int
	}{
		{"no token", "hetznercloud/hcloud", "", http.StatusForbidden},
		{"bad token", "hetznercloud/hcloud", "nope", http.StatusForbidden},
		{"token for another site", "hetznercloud/hcloud", "other-host", http.StatusForbidden},
		{"token for another action", "hetznercloud/hcloud", "other-action", http.StatusForbidden},
		{"not listed", "someone/unknown", "ok", http.StatusNotFound},
		{"never built", "hashicorp/google-beta", "ok", http.StatusNotFound},
		{"malformed", "../../etc", "ok", http.StatusBadRequest},
	} {
		code, _ := post(t, srv, "9.9.9.9, 35.0.0.1", c.provider, c.token)
		eq(t, c.name, code, c.code)
	}
}

func TestProviderRequestRateLimit(t *testing.T) {
	srv, q := requestServer(t)
	q.limit.perIP = 2
	for i, want := range []int{http.StatusForbidden, http.StatusForbidden, http.StatusTooManyRequests} {
		code, _ := post(t, srv, "3.3.3.3, 35.0.0.1", "hetznercloud/hcloud", "nope")
		eq(t, "attempt "+string(rune('1'+i)), code, want)
	}
	// Another visitor is unaffected.
	code, _ := post(t, srv, "4.4.4.4, 35.0.0.1", "hetznercloud/hcloud", "ok")
	eq(t, "other visitor", code, http.StatusOK)
}

func TestLimiterWindow(t *testing.T) {
	l := &limiter{perIP: 1, total: 2, window: time.Hour, byIP: map[string][]time.Time{}}
	t0 := time.Unix(0, 0)
	eq(t, "a first", l.allow("a", t0), true)
	eq(t, "a again", l.allow("a", t0.Add(time.Minute)), false)
	eq(t, "b first", l.allow("b", t0.Add(time.Minute)), true)
	eq(t, "c over total", l.allow("c", t0.Add(2*time.Minute)), false)
	eq(t, "a after the window", l.allow("a", t0.Add(61*time.Minute)), true)
}

func TestProviderRequestsOff(t *testing.T) {
	srv := httptest.NewServer((&registry{src: newSource(site, "", 0)}).httpHandler())
	defer srv.Close()
	resp, err := http.Get(srv.URL + "/api/provider-requests")
	if err != nil {
		t.Fatal(err)
	}
	b, _ := io.ReadAll(resp.Body)
	resp.Body.Close()
	if !strings.Contains(string(b), `"enabled":false`) {
		t.Errorf("GET when off = %s", b)
	}
	code, _ := post(t, srv, "", "hetznercloud/hcloud", "ok")
	eq(t, "POST when off", code, http.StatusServiceUnavailable)
	s := newSession(t)
	r := s.rpc("tools/call", map[string]any{"name": "get_provider_requests"})
	if !strings.Contains(fmtJSON(r), "hosted server") {
		t.Errorf("tool when off = %v", r)
	}
}

func fmtJSON(v any) string { b, _ := json.Marshal(v); return string(b) }

// The Firestore REST calls: the commit's shape, a repeat visitor's failed
// precondition, and the paged list.
func TestFirestoreREST(t *testing.T) {
	var commits []map[string]any
	n := 0
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") != "Bearer tok" {
			http.Error(w, "no auth", 401)
			return
		}
		switch {
		case r.Method == http.MethodPost && strings.HasSuffix(r.URL.Path, "/documents:commit"):
			var body map[string]any
			json.NewDecoder(r.Body).Decode(&body)
			commits = append(commits, body)
			if len(commits) == 2 { // the repeat
				w.WriteHeader(400)
				io.WriteString(w, `{"error":{"code":400,"status":"FAILED_PRECONDITION"}}`)
				return
			}
			n++
			io.WriteString(w, `{"writeResults":[{},{"transformResults":[{"integerValue":"`+string(rune('0'+n))+`"}]}]}`)
		case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/providerRequests/hetznercloud~hcloud"):
			io.WriteString(w, `{"fields":{"provider":{"stringValue":"hetznercloud/hcloud"},"count":{"integerValue":"1"}}}`)
		case r.Method == http.MethodGet && strings.HasSuffix(r.URL.Path, "/providerRequests"):
			if r.URL.Query().Get("pageToken") == "" {
				io.WriteString(w, `{"documents":[{"fields":{"provider":{"stringValue":"hetznercloud/hcloud"},"count":{"integerValue":"1"}}}],"nextPageToken":"p2"}`)
				return
			}
			io.WriteString(w, `{"documents":[{"fields":{"provider":{"stringValue":"vercel/vercel"},"count":{"integerValue":"4"}}}]}`)
		default:
			http.NotFound(w, r)
		}
	}))
	defer fake.Close()
	// The store builds URLs from base; point base's host at the fake.
	f := &firestore{
		base:   fake.URL + "/v1/projects/p/databases/registry/documents",
		client: fake.Client(),
		token:  func(context.Context) (string, error) { return "tok", nil },
	}
	ctx := context.Background()
	c, added, err := f.add(ctx, "hetznercloud/hcloud", "v1")
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "count", c, 1)
	eq(t, "added", added, true)
	w := commits[0]["writes"].([]any)
	eq(t, "writes", len(w), 2)
	eq(t, "visitor precondition", fmtJSON(w[0].(map[string]any)["currentDocument"]), `{"exists":false}`)
	if !strings.Contains(fmtJSON(w[1]), `"increment":{"integerValue":"1"}`) {
		t.Errorf("increment write = %s", fmtJSON(w[1]))
	}
	c, added, err = f.add(ctx, "hetznercloud/hcloud", "v1")
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "repeat count", c, 1)
	eq(t, "repeat added", added, false)
	all, err := f.counts(ctx)
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "paged counts", fmtJSON(all), `{"hetznercloud/hcloud":1,"vercel/vercel":4}`)
}

func TestTurnstileVerify(t *testing.T) {
	var got map[string]string
	fake := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		r.ParseForm()
		got = map[string]string{"secret": r.Form.Get("secret"), "response": r.Form.Get("response"), "remoteip": r.Form.Get("remoteip")}
		io.WriteString(w, `{"success":true,"hostname":"registry.highfivelabs.dev","action":"provider-request"}`)
	}))
	defer fake.Close()
	old := turnstileURL
	turnstileURL = fake.URL
	defer func() { turnstileURL = old }()
	q := &requests{secret: "s3cret"}
	v, err := q.turnstile(context.Background(), "tok", "1.2.3.4")
	if err != nil {
		t.Fatal(err)
	}
	eq(t, "form", fmtJSON(got), `{"remoteip":"1.2.3.4","response":"tok","secret":"s3cret"}`)
	eq(t, "success", v.Success, true)
	eq(t, "action", v.Action, requestAction)
}
