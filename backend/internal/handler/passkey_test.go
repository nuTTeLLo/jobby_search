package handler

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"job-tracker-backend/internal/auth"
	"job-tracker-backend/internal/service"
)

func newTestPasskeyHandler(t *testing.T) http.Handler {
	t.Helper()
	wa, err := auth.NewWebAuthn("https://app.example")
	if err != nil {
		t.Fatal(err)
	}
	sessions := service.NewAuthService(nil, nil, nil, "secret", time.Hour)
	return NewPasskeyHandler(service.NewPasskeyService(wa, nil, nil, sessions)).LoginRoutes()
}

func TestPasskeyBeginLoginReturnsOptions(t *testing.T) {
	rec := httptest.NewRecorder()
	newTestPasskeyHandler(t).ServeHTTP(rec, httptest.NewRequest("POST", "/begin", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d", rec.Code)
	}
	var body struct {
		Data struct {
			CeremonyID string `json:"ceremony_id"`
			Options    struct {
				Challenge        string `json:"challenge"`
				RPID             string `json:"rpId"`
				UserVerification string `json:"userVerification"`
			} `json:"options"`
		} `json:"data"`
	}
	if err := json.NewDecoder(rec.Body).Decode(&body); err != nil {
		t.Fatal(err)
	}
	d := body.Data
	if d.CeremonyID == "" || d.Options.Challenge == "" || d.Options.RPID != "app.example" || d.Options.UserVerification != "required" {
		t.Errorf("begin = %+v", d)
	}
}

// The frontend shows a message per error code, and must never see a 401 here:
// its axios interceptor treats 401 as a lapsed session and reloads /login.
func TestPasskeyFinishLoginErrors(t *testing.T) {
	cases := []struct {
		name, body string
		status     int
		code       string
	}{
		{"not json", "nope", http.StatusBadRequest, "invalid_request"},
		{"no credential", `{"ceremony_id":"x"}`, http.StatusBadRequest, "invalid_request"},
		{"unknown ceremony", `{"ceremony_id":"x","credential":{}}`, http.StatusBadRequest, "expired"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rec := httptest.NewRecorder()
			newTestPasskeyHandler(t).ServeHTTP(rec, httptest.NewRequest("POST", "/finish", strings.NewReader(tc.body)))
			var body struct {
				Error string `json:"error"`
			}
			json.NewDecoder(rec.Body).Decode(&body)
			if rec.Code != tc.status || body.Error != tc.code {
				t.Errorf("got %d %q, want %d %q", rec.Code, body.Error, tc.status, tc.code)
			}
		})
	}
}
