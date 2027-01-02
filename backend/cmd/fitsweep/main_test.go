package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"job-tracker-backend/internal/domain"
)

func TestGroupByRole(t *testing.T) {
	roles := groupByRole([]domain.UnscoredDiscoveredJob{
		{ID: "1", MatchKey: "acme|dev", Source: "linkedin", Description: "short"},
		{ID: "2", MatchKey: "globex|dev"},
		{ID: "3", MatchKey: "acme|dev", Source: "seek", Description: "a longer description"},
	})
	if len(roles) != 2 {
		t.Fatalf("want 2 roles, got %d", len(roles))
	}
	if strings.Join(roles[0].ids, ",") != "1,3" || roles[0].job.Source != "seek" {
		t.Errorf("same role should share ids and score the fuller copy, got %+v", roles[0])
	}
}

func TestFormatTelegram(t *testing.T) {
	now := time.Date(2026, 10, 27, 9, 30, 0, 0, time.UTC)
	role := func(score int, company string) scoredRole {
		return scoredRole{
			job: domain.UnscoredDiscoveredJob{CompanyName: company, JobTitle: "Engineer", JobURL: "https://example.com/" + company},
			fit: &domain.Fit{Score: score, Summary: company + " summary.", Flags: nil},
		}
	}

	if got := formatTelegram(nil, nil, now, ""); got != "" {
		t.Errorf("nothing scored and no warnings should send nothing, got %q", got)
	}

	got := formatTelegram([]scoredRole{role(4, "Acme"), role(2, "Initech"), role(5, "Globex"), role(3, "Hooli")}, nil, now, "https://tracker/discovered")
	if !strings.Contains(got, "Scored 4 roles: 2 good or better, 1 possible, 1 weak.") {
		t.Errorf("missing counts:\n%s", got)
	}
	if strings.Index(got, "Globex") > strings.Index(got, "Acme") {
		t.Errorf("5/5 should come before 4/5:\n%s", got)
	}
	if strings.Contains(got, "Initech") || strings.Contains(got, "Hooli") {
		t.Errorf("only scores of 4 and up should be listed:\n%s", got)
	}

	weakOnly := formatTelegram([]scoredRole{role(2, "Initech")}, []string{"one failed"}, now, "")
	if !strings.Contains(weakOnly, "No strong fits today.") || !strings.Contains(weakOnly, "• one failed") {
		t.Errorf("unexpected message:\n%s", weakOnly)
	}
}

func TestCheckClaudeToken(t *testing.T) {
	cfg := &config{} // no Telegram, so nothing is sent
	t.Setenv("CLAUDE_CODE_OAUTH_TOKEN", "")
	if err := checkClaudeToken(context.Background(), cfg, false); err == nil ||
		!strings.Contains(err.Error(), "claude setup-token") {
		t.Errorf("a missing token should fail with the setup hint, got %v", err)
	}
	t.Setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-test")
	if err := checkClaudeToken(context.Background(), cfg, false); err != nil {
		t.Errorf("a set token should pass, got %v", err)
	}
}

func TestCheckTrackerURL(t *testing.T) {
	for raw, ok := range map[string]bool{
		"https://tracker.example.ts.net": true,
		"http://localhost:8081":          true,
		"http://LocalHost:8081":          true,
		"http://[0:0:0:0:0:0:0:1]:8081":  true,
		"http://127.0.0.1:8081":          true,
		"http://tracker.example.ts.net":  false,
		"http://job-tracker-backend":     false,
		"ftp://tracker":                  false,
		"not a url":                      false,
	} {
		if err := checkTrackerURL(raw); (err == nil) != ok {
			t.Errorf("%s: got err=%v, want ok=%v", raw, err, ok)
		}
	}
}

func TestAConflictOnAFitWriteIsItsOwnError(t *testing.T) {
	var sent map[string]interface{}
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		json.Unmarshal(body, &sent)
		w.WriteHeader(http.StatusConflict)
		w.Write([]byte(`{"success":false,"error":"The posting now has a description; score it from that"}`))
	}))
	defer server.Close()
	client := &trackerClient{baseURL: server.URL, token: "t", http: server.Client()}
	blind := true
	err := client.do(context.Background(), http.MethodPut, "/api/discovered-jobs/x/fit",
		&domain.Fit{Score: 2, WithoutDescription: &blind}, nil)
	var status *httpStatusError
	if !errors.As(err, &status) || status.code != http.StatusConflict {
		t.Fatalf("got %v, want an HTTP 409 httpStatusError", err)
	}
	if sent["without_description"] != true {
		t.Errorf("the flag was not sent: %v", sent)
	}
}
