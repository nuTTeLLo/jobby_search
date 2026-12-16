package middleware

import (
	"context"
	"encoding/json"
	"net/http"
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
