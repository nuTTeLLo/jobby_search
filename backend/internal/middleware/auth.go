package middleware

import (
	"context"
	"encoding/json"
	"net/http"
	"regexp"
	"strings"
	"time"

	"job-tracker-backend/internal/auth"
	"job-tracker-backend/pkg/response"
)

type contextKey string

const UserIDKey contextKey = "userID"

// SignedInAtKey holds when the request's session token was issued, i.e. when
// the user last proved who they are.
const SignedInAtKey contextKey = "signedInAt"

func Authenticate(jwtSecret string) func(http.Handler) http.Handler {
	return func(next http.Handler) http.Handler {
		return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			header := r.Header.Get("Authorization")
			if !strings.HasPrefix(header, "Bearer ") {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				json.NewEncoder(w).Encode(response.Error("missing or invalid authorization header"))
				return
			}

			tokenStr := strings.TrimPrefix(header, "Bearer ")
			claims, err := auth.ValidateToken(tokenStr, jwtSecret)
			// A view token is scoped to one attachment and travels in URLs;
			// it must never stand in for a session token on the API.
			if err == nil && claims.Purpose != "" {
				err = auth.ErrInvalidToken
			}
			if err != nil {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusUnauthorized)
				json.NewEncoder(w).Encode(response.Error("invalid or expired token"))
				return
			}
			// A scoped token may call only the routes its scope allows; any other
			// scope, one this build doesn't know, allows nothing.
			if claims.Scope != "" && !ScopeAllows(claims.Scope, r.Method, r.URL.Path) {
				w.Header().Set("Content-Type", "application/json")
				w.WriteHeader(http.StatusForbidden)
				json.NewEncoder(w).Encode(response.Error("this token may not call " + r.Method + " " + r.URL.Path))
				return
			}

			ctx := context.WithValue(r.Context(), UserIDKey, claims.UserID)
			if claims.IssuedAt != nil {
				ctx = context.WithValue(ctx, SignedInAtKey, claims.IssuedAt.Time)
			}
			next.ServeHTTP(w, r.WithContext(ctx))
		})
	}
}

func UserIDFromContext(ctx context.Context) string {
	id, _ := ctx.Value(UserIDKey).(string)
	return id
}

// SignedInAtFromContext is when the session token was issued; the zero time
// if the token carried no issue time.
func SignedInAtFromContext(ctx context.Context) time.Time {
	t, _ := ctx.Value(SignedInAtKey).(time.Time)
	return t
}

// scraperRoutes are the routes a ScopeScraper token may call: the board scrapes'
// ingest, the fit sweep's reads and writes, and the installers' account check.
var scraperRoutes = []struct {
	method string
	path   *regexp.Regexp
}{
	{http.MethodGet, regexp.MustCompile(`^/api/auth/me$`)},
	{http.MethodPost, regexp.MustCompile(`^/api/discovered-jobs/?$`)},
	{http.MethodGet, regexp.MustCompile(`^/api/discovered-jobs/unscored/?$`)},
	{http.MethodPut, regexp.MustCompile(`^/api/discovered-jobs/[^/]+/fit/?$`)},
	{http.MethodGet, regexp.MustCompile(`^/api/profile/?$`)},
}

// ScopeAllows reports whether a token with this scope may make this request.
func ScopeAllows(scope, method, path string) bool {
	if scope != auth.ScopeScraper {
		return false
	}
	for _, route := range scraperRoutes {
		if route.method == method && route.path.MatchString(path) {
			return true
		}
	}
	return false
}
