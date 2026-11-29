// SPDX-License-Identifier: Apache-2.0

// Provider requests: a visitor asks for operators for a Terraform provider the
// registry does not cover yet, and the registry keeps a count per provider
// (HFL-859). The counts are the demand signal that picks the next providers.
//
//	GET  /api/provider-requests   {"enabled", "siteKey", "counts": {"ns/name": n}}
//	POST /api/provider-requests   {"provider": "ns/name", "token": "<Turnstile token>"}
//	                              -> {"provider", "count", "added"}
//
// A request counts only if:
//   - Cloudflare Turnstile says a person solved the challenge, for this
//     site's hostname and the "provider-request" action (each token is
//     single-use);
//   - the provider is one the registry lists (the Terraform Registry's most
//     downloaded, or a provider it covers);
//   - this visitor has not asked for this provider before. A visitor is an
//     HMAC of the client IP and the provider under a secret salt. Neither the
//     IP nor anything else about the person is stored;
//   - this instance's rate limits allow it (per IP and overall).
//
// Counts live in Firestore (projects/<project>/databases/<db>), reached over
// its REST API with the service account's token from the metadata server, so
// the server stays on the standard library. Without TURNSTILE_SECRET the
// feature is off: GET says enabled=false and the page keeps its GitHub link.
package main

import (
	"bytes"
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"sync"
	"time"
)

// requestStore keeps the counts. add records one visitor's request for a
// provider and returns the provider's count; added is false when this
// visitor had already asked (the count is unchanged).
type requestStore interface {
	add(ctx context.Context, provider, visitor string) (count int, added bool, err error)
	counts(ctx context.Context) (map[string]int, error)
}

// requests is the feature: its configuration, store, verifier and limits.
type requests struct {
	siteKey string
	secret  string
	salt    []byte
	hosts   map[string]bool // hostnames a Turnstile token may come from
	store   requestStore
	verify  func(ctx context.Context, token, ip string) (turnstileResult, error)
	limit   *limiter

	mu     sync.Mutex
	cached map[string]int
	at     time.Time
}

const requestAction = "provider-request"

// newRequestsFromEnv configures the feature from the environment, or returns
// nil (off) when TURNSTILE_SECRET is unset.
//
//	TURNSTILE_SITE_KEY, TURNSTILE_SECRET   the widget's keys (Cloudflare dashboard)
//	REQUEST_SALT                           secret for the visitor HMAC (required)
//	REQUEST_HOSTS                          comma-separated hostnames, default registry.highfivelabs.dev
//	FIRESTORE_DATABASE                     default "registry"
//	GOOGLE_CLOUD_PROJECT                   default: the metadata server's project
//	REQUEST_STORE=memory                   counts in memory, for local runs (no Firestore)
func newRequestsFromEnv() (*requests, error) {
	secret := os.Getenv("TURNSTILE_SECRET")
	if secret == "" {
		return nil, nil
	}
	salt := os.Getenv("REQUEST_SALT")
	if len(salt) < 16 {
		return nil, errors.New("provider requests: REQUEST_SALT must be set (at least 16 characters) with TURNSTILE_SECRET")
	}
	hosts := map[string]bool{}
	for _, h := range strings.Split(envOr("REQUEST_HOSTS", "registry.highfivelabs.dev"), ",") {
		if h = strings.TrimSpace(h); h != "" {
			hosts[h] = true
		}
	}
	if os.Getenv("REQUEST_STORE") == "memory" {
		r := &requests{siteKey: os.Getenv("TURNSTILE_SITE_KEY"), secret: secret, salt: []byte(salt), hosts: hosts, store: newMemStore(), limit: newLimiter()}
		r.verify = r.turnstile
		return r, nil
	}
	md := &metadata{client: &http.Client{Timeout: 5 * time.Second}}
	project := os.Getenv("GOOGLE_CLOUD_PROJECT")
	if project == "" {
		p, err := md.get(context.Background(), "project/project-id")
		if err != nil {
			return nil, fmt.Errorf("provider requests: no GOOGLE_CLOUD_PROJECT and no metadata server: %w", err)
		}
		project = p
	}
	r := &requests{
		siteKey: os.Getenv("TURNSTILE_SITE_KEY"),
		secret:  secret,
		salt:    []byte(salt),
		hosts:   hosts,
		store: &firestore{
			base:   fmt.Sprintf("https://firestore.googleapis.com/v1/projects/%s/databases/%s/documents", project, envOr("FIRESTORE_DATABASE", "registry")),
			client: &http.Client{Timeout: 10 * time.Second},
			token:  md.token,
		},
		limit: newLimiter(),
	}
	r.verify = r.turnstile
	return r, nil
}

func envOr(k, def string) string {
	if v := os.Getenv(k); v != "" {
		return v
	}
	return def
}

var providerName = regexp.MustCompile(`^[a-z0-9][a-z0-9_-]{0,63}/[a-z0-9][a-z0-9_-]{0,63}$`)

// requestable is every Terraform provider the registry lists: the most
// downloaded (the Coverage page's long tail) and those it covers, less those
// registry.yaml's not_requestable says we will never build.
func (r *registry) requestable() (map[string]bool, error) {
	c, err := r.cat()
	if err != nil {
		return nil, err
	}
	ok := map[string]bool{}
	for _, p := range c.Terraform.Top {
		ok[strings.ToLower(p.Name)] = true
	}
	for _, p := range c.Terraform.Providers {
		ok[strings.ToLower(p.Name)] = true
	}
	for p := range c.NotRequestable {
		delete(ok, strings.ToLower(p))
	}
	return ok, nil
}

// clientIP is the address the load balancer saw. Google's external
// Application Load Balancer appends "<client>, <load balancer>" to
// X-Forwarded-For, so the second-to-last entry is the client whatever the
// client itself sent; without the header (local runs) it is the peer.
func clientIP(req *http.Request) string {
	if xff := req.Header.Get("X-Forwarded-For"); xff != "" {
		parts := strings.Split(xff, ",")
		if len(parts) >= 2 {
			return strings.TrimSpace(parts[len(parts)-2])
		}
		return strings.TrimSpace(parts[0])
	}
	host, _, err := net.SplitHostPort(req.RemoteAddr)
	if err != nil {
		return req.RemoteAddr
	}
	return host
}

func (q *requests) visitor(ip, provider string) string {
	m := hmac.New(sha256.New, q.salt)
	m.Write([]byte(ip + "\x00" + provider))
	return hex.EncodeToString(m.Sum(nil))
}

// countsCached answers GET from a copy at most a minute old: the counts are a
// trend, and every page view of Coverage asks.
func (q *requests) countsCached(ctx context.Context) (map[string]int, error) {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.cached != nil && time.Since(q.at) < time.Minute {
		return q.cached, nil
	}
	c, err := q.store.counts(ctx)
	if err != nil {
		return nil, err
	}
	q.cached, q.at = c, time.Now()
	return c, nil
}

func (q *requests) bump(provider string, count int) {
	q.mu.Lock()
	defer q.mu.Unlock()
	if q.cached != nil {
		q.cached[provider] = count
	}
}

// handleRequests serves /api/provider-requests.
func (r *registry) handleRequests(w http.ResponseWriter, req *http.Request) {
	h := w.Header()
	h.Set("Cache-Control", "no-store")
	h.Set("Content-Type", "application/json")
	send := func(code int, body any) {
		w.WriteHeader(code)
		json.NewEncoder(w).Encode(body)
	}
	fail := func(code int, msg string) { send(code, map[string]string{"error": msg}) }
	q := r.requests
	switch req.Method {
	case http.MethodGet, http.MethodHead:
		if q == nil {
			send(http.StatusOK, map[string]any{"enabled": false, "counts": map[string]int{}})
			return
		}
		c, err := q.countsCached(req.Context())
		if err != nil {
			logEvent("provider_requests_error", map[string]any{"op": "counts", "error": err.Error()})
			fail(http.StatusBadGateway, "counts unavailable")
			return
		}
		send(http.StatusOK, map[string]any{"enabled": true, "siteKey": q.siteKey, "counts": c})
	case http.MethodPost:
		if q == nil {
			fail(http.StatusServiceUnavailable, "provider requests are not enabled here")
			return
		}
		var body struct{ Provider, Token string }
		if err := json.NewDecoder(io.LimitReader(req.Body, 8<<10)).Decode(&body); err != nil {
			fail(http.StatusBadRequest, `want {"provider": "namespace/name", "token": "..."}`)
			return
		}
		p := strings.ToLower(strings.TrimSpace(body.Provider))
		if !providerName.MatchString(p) {
			fail(http.StatusBadRequest, "provider: a Terraform provider address, namespace/name")
			return
		}
		ok, err := r.requestable()
		if err != nil {
			fail(http.StatusBadGateway, "catalog unavailable")
			return
		}
		if !ok[p] {
			fail(http.StatusNotFound, "not a provider the registry lists")
			return
		}
		ip := clientIP(req)
		if !q.limit.allow(ip, time.Now()) {
			h.Set("Retry-After", "3600")
			fail(http.StatusTooManyRequests, "too many requests; try again later")
			return
		}
		if body.Token == "" {
			fail(http.StatusForbidden, "the challenge was not solved")
			return
		}
		v, err := q.verify(req.Context(), body.Token, ip)
		if err != nil {
			logEvent("provider_requests_error", map[string]any{"op": "verify", "error": err.Error()})
			fail(http.StatusBadGateway, "could not check the challenge")
			return
		}
		if !v.Success || !q.hosts[v.Hostname] || v.Action != requestAction {
			logEvent("provider_request_refused", map[string]any{"provider": p, "codes": v.ErrorCodes, "hostname": v.Hostname, "action": v.Action})
			fail(http.StatusForbidden, "the challenge was not accepted")
			return
		}
		n, added, err := q.store.add(req.Context(), p, q.visitor(ip, p))
		if err != nil {
			logEvent("provider_requests_error", map[string]any{"op": "add", "error": err.Error()})
			fail(http.StatusBadGateway, "could not record the request")
			return
		}
		if added {
			q.bump(p, n)
		}
		logEvent("provider_request", map[string]any{"provider": p, "added": added, "count": n})
		send(http.StatusOK, map[string]any{"provider": p, "count": n, "added": added})
	default:
		h.Set("Allow", "GET, HEAD, POST")
		fail(http.StatusMethodNotAllowed, "GET or POST")
	}
}

// providerRequests answers the MCP tool get_provider_requests.
func (r *registry) providerRequests(ctx context.Context) (any, error) {
	if r.requests == nil {
		return nil, &toolError{"provider requests are counted only by the hosted server, https://registry.highfivelabs.dev/mcp"}
	}
	c, err := r.requests.countsCached(ctx)
	if err != nil {
		return nil, err
	}
	type row struct {
		Provider string `json:"provider"`
		Requests int    `json:"requests"`
	}
	out := []row{}
	for p, n := range c {
		out = append(out, row{p, n})
	}
	sort.Slice(out, func(i, j int) bool {
		if out[i].Requests != out[j].Requests {
			return out[i].Requests > out[j].Requests
		}
		return out[i].Provider < out[j].Provider
	})
	return map[string]any{"providers": out}, nil
}

// memStore is requestStore in memory: tests, and local runs (REQUEST_STORE=memory).
type memStore struct {
	mu   sync.Mutex
	n    map[string]int
	seen map[string]bool
}

func newMemStore() *memStore { return &memStore{n: map[string]int{}, seen: map[string]bool{}} }

func (m *memStore) add(_ context.Context, p, v string) (int, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.seen[v] {
		return m.n[p], false, nil
	}
	m.seen[v] = true
	m.n[p]++
	return m.n[p], true, nil
}

func (m *memStore) counts(context.Context) (map[string]int, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	out := map[string]int{}
	for k, v := range m.n {
		out[k] = v
	}
	return out, nil
}

// ---------------------------------------------------------------- Turnstile

type turnstileResult struct {
	Success    bool     `json:"success"`
	Hostname   string   `json:"hostname"`
	Action     string   `json:"action"`
	ErrorCodes []string `json:"error-codes"`
}

var turnstileURL = "https://challenges.cloudflare.com/turnstile/v0/siteverify"

func (q *requests) turnstile(ctx context.Context, token, ip string) (turnstileResult, error) {
	var out turnstileResult
	form := url.Values{"secret": {q.secret}, "response": {token}, "remoteip": {ip}}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, turnstileURL, strings.NewReader(form.Encode()))
	if err != nil {
		return out, err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	resp, err := (&http.Client{Timeout: 10 * time.Second}).Do(req)
	if err != nil {
		return out, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return out, fmt.Errorf("siteverify: %s", resp.Status)
	}
	return out, json.NewDecoder(io.LimitReader(resp.Body, 64<<10)).Decode(&out)
}

// ---------------------------------------------------------------- rate limits

// limiter is per instance (Cloud Run runs a few at most): per IP, at most
// perIP requests an hour; overall, at most total an hour.
type limiter struct {
	mu           sync.Mutex
	perIP, total int
	window       time.Duration
	byIP         map[string][]time.Time
	all          []time.Time
}

func newLimiter() *limiter {
	return &limiter{perIP: 10, total: 600, window: time.Hour, byIP: map[string][]time.Time{}}
}

func (l *limiter) allow(ip string, now time.Time) bool {
	l.mu.Lock()
	defer l.mu.Unlock()
	cut := now.Add(-l.window)
	keep := func(ts []time.Time) []time.Time {
		i := 0
		for i < len(ts) && !ts[i].After(cut) {
			i++
		}
		return ts[i:]
	}
	l.all = keep(l.all)
	ts := keep(l.byIP[ip])
	if len(ts) == 0 {
		delete(l.byIP, ip)
	}
	if len(l.all) >= l.total || len(ts) >= l.perIP {
		if len(ts) > 0 {
			l.byIP[ip] = ts
		}
		return false
	}
	l.byIP[ip] = append(ts, now)
	l.all = append(l.all, now)
	if len(l.byIP) > 10000 { // forget the oldest-looking entries rather than grow
		for k, v := range l.byIP {
			if len(keep(v)) == 0 {
				delete(l.byIP, k)
			}
		}
	}
	return true
}

// ---------------------------------------------------------------- Firestore

// firestore keeps two collections:
//
//	providerRequests/<ns>~<name>   {provider: "ns/name", count: n}
//	requestVisitors/<hmac>         {at: time}   (one per visitor and provider)
//
// add writes both in one commit; the visitor document's exists=false
// precondition makes a repeat fail the whole commit, so a count never
// moves twice for one visitor.
type firestore struct {
	base   string // .../projects/<p>/databases/<db>/documents
	client *http.Client
	token  func(ctx context.Context) (string, error)
}

func docID(provider string) string { return strings.ReplaceAll(provider, "/", "~") }

func (f *firestore) call(ctx context.Context, method, u string, body any, out any) (int, error) {
	var rd io.Reader
	if body != nil {
		b, err := json.Marshal(body)
		if err != nil {
			return 0, err
		}
		rd = bytes.NewReader(b)
	}
	req, err := http.NewRequestWithContext(ctx, method, u, rd)
	if err != nil {
		return 0, err
	}
	tok, err := f.token(ctx)
	if err != nil {
		return 0, err
	}
	req.Header.Set("Authorization", "Bearer "+tok)
	req.Header.Set("Content-Type", "application/json")
	resp, err := f.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 4<<20))
	if resp.StatusCode/100 != 2 {
		return resp.StatusCode, fmt.Errorf("firestore %s: %s: %s", method, resp.Status, bytes.TrimSpace(b))
	}
	if out != nil {
		return resp.StatusCode, json.Unmarshal(b, out)
	}
	return resp.StatusCode, nil
}

func (f *firestore) docName(path string) string {
	// base is https://firestore.googleapis.com/v1/<name prefix>
	return strings.TrimPrefix(f.base, "https://firestore.googleapis.com/v1/") + "/" + path
}

func (f *firestore) add(ctx context.Context, provider, visitor string) (int, bool, error) {
	commit := strings.TrimSuffix(f.base, "/documents") + "/documents:commit"
	body := map[string]any{"writes": []any{
		map[string]any{
			"update": map[string]any{
				"name":   f.docName("requestVisitors/" + visitor),
				"fields": map[string]any{"at": map[string]any{"timestampValue": time.Now().UTC().Format(time.RFC3339)}},
			},
			"currentDocument": map[string]any{"exists": false},
		},
		map[string]any{
			"update": map[string]any{
				"name":   f.docName("providerRequests/" + docID(provider)),
				"fields": map[string]any{"provider": map[string]any{"stringValue": provider}},
			},
			"updateMask":       map[string]any{"fieldPaths": []string{"provider"}},
			"updateTransforms": []any{map[string]any{"fieldPath": "count", "increment": map[string]any{"integerValue": "1"}}},
		},
	}}
	var out struct {
		WriteResults []struct {
			TransformResults []fsValue `json:"transformResults"`
		} `json:"writeResults"`
	}
	code, err := f.call(ctx, http.MethodPost, commit, body, &out)
	if err != nil {
		// A repeat visitor: the precondition fails (FAILED_PRECONDITION, 400,
		// or ALREADY_EXISTS, 409). Answer with the count as it stands.
		if code == http.StatusBadRequest && strings.Contains(err.Error(), "FAILED_PRECONDITION") || code == http.StatusConflict {
			n, err := f.count(ctx, provider)
			return n, false, err
		}
		return 0, false, err
	}
	if len(out.WriteResults) == 2 && len(out.WriteResults[1].TransformResults) == 1 {
		return out.WriteResults[1].TransformResults[0].int(), true, nil
	}
	n, err := f.count(ctx, provider)
	return n, true, err
}

type fsValue struct {
	IntegerValue string `json:"integerValue"`
	StringValue  string `json:"stringValue"`
}

func (v fsValue) int() int { n, _ := strconv.Atoi(v.IntegerValue); return n }

type fsDoc struct {
	Fields map[string]fsValue `json:"fields"`
}

func (f *firestore) count(ctx context.Context, provider string) (int, error) {
	var d fsDoc
	code, err := f.call(ctx, http.MethodGet, f.base+"/providerRequests/"+url.PathEscape(docID(provider)), nil, &d)
	if code == http.StatusNotFound {
		return 0, nil
	}
	if err != nil {
		return 0, err
	}
	return d.Fields["count"].int(), nil
}

func (f *firestore) counts(ctx context.Context) (map[string]int, error) {
	out := map[string]int{}
	page := ""
	for {
		u := f.base + "/providerRequests?pageSize=300&mask.fieldPaths=provider&mask.fieldPaths=count"
		if page != "" {
			u += "&pageToken=" + url.QueryEscape(page)
		}
		var res struct {
			Documents     []fsDoc `json:"documents"`
			NextPageToken string  `json:"nextPageToken"`
		}
		if _, err := f.call(ctx, http.MethodGet, u, nil, &res); err != nil {
			return nil, err
		}
		for _, d := range res.Documents {
			if p := d.Fields["provider"].StringValue; p != "" {
				out[p] = d.Fields["count"].int()
			}
		}
		if page = res.NextPageToken; page == "" {
			return out, nil
		}
	}
}

// ---------------------------------------------------------------- metadata server

// metadata reads the Cloud Run metadata server: the project and the service
// account's access token, cached until shortly before it expires.
type metadata struct {
	client *http.Client
	mu     sync.Mutex
	tok    string
	exp    time.Time
}

var metadataBase = "http://metadata.google.internal/computeMetadata/v1/"

func (m *metadata) get(ctx context.Context, path string) (string, error) {
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, metadataBase+path, nil)
	if err != nil {
		return "", err
	}
	req.Header.Set("Metadata-Flavor", "Google")
	resp, err := m.client.Do(req)
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	b, _ := io.ReadAll(io.LimitReader(resp.Body, 64<<10))
	if resp.StatusCode != http.StatusOK {
		return "", fmt.Errorf("metadata %s: %s", path, resp.Status)
	}
	return string(b), nil
}

func (m *metadata) token(ctx context.Context) (string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.tok != "" && time.Until(m.exp) > time.Minute {
		return m.tok, nil
	}
	b, err := m.get(ctx, "instance/service-accounts/default/token")
	if err != nil {
		return "", err
	}
	var t struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int    `json:"expires_in"`
	}
	if err := json.Unmarshal([]byte(b), &t); err != nil {
		return "", err
	}
	m.tok, m.exp = t.AccessToken, time.Now().Add(time.Duration(t.ExpiresIn)*time.Second)
	return m.tok, nil
}
