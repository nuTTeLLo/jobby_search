package middleware

import (
	"net/http"
	"net/http/httptest"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"

	"job-tracker-backend/internal/auth"
)

func TestScopeAllowsOnlyTheScraperRoutes(t *testing.T) {
	allowed := []struct{ method, path string }{
		{http.MethodGet, "/api/auth/me"},
		{http.MethodPost, "/api/discovered-jobs"},
		{http.MethodGet, "/api/discovered-jobs/unscored"},
		{http.MethodPut, "/api/discovered-jobs/abc-123/fit"},
		{http.MethodGet, "/api/profile"},
	}
	for _, r := range allowed {
		if !ScopeAllows(auth.ScopeScraper, r.method, r.path) {
			t.Errorf("a scraper token should be allowed %s %s", r.method, r.path)
		}
	}
	denied := []struct{ method, path string }{
		{http.MethodGet, "/api/jobs"},
		{http.MethodGet, "/api/jobs/1/attachments/2/download"},
		{http.MethodPut, "/api/profile"},
		{http.MethodPost, "/api/auth/passkeys/register/begin"},
		{http.MethodGet, "/api/discovered-jobs"},
		{http.MethodPatch, "/api/discovered-jobs/1/dismiss"},
		{http.MethodPut, "/api/discovered-jobs/1/fit/extra"},
	}
	for _, r := range denied {
		if ScopeAllows(auth.ScopeScraper, r.method, r.path) {
			t.Errorf("a scraper token should not be allowed %s %s", r.method, r.path)
		}
	}
	if ScopeAllows("something-new", http.MethodGet, "/api/auth/me") {
		t.Error("an unknown scope should allow nothing")
	}
}

func TestAuthenticateRefusesAScopedTokenOffItsRoutes(t *testing.T) {
	secret := "test-secret-that-is-long-enough!!"
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, auth.Claims{
		UserID: "u", Scope: auth.ScopeScraper,
		RegisteredClaims: jwt.RegisteredClaims{ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour))},
	}).SignedString([]byte(secret))
	if err != nil {
		t.Fatal(err)
	}
	ok := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) { w.WriteHeader(http.StatusOK) })
	handler := Authenticate(secret)(ok)
	for path, want := range map[string]int{"/api/discovered-jobs/unscored": http.StatusOK, "/api/jobs": http.StatusForbidden} {
		req := httptest.NewRequest(http.MethodGet, path, nil)
		req.Header.Set("Authorization", "Bearer "+token)
		rec := httptest.NewRecorder()
		handler.ServeHTTP(rec, req)
		if rec.Code != want {
			t.Errorf("GET %s: got %d, want %d", path, rec.Code, want)
		}
	}
}
