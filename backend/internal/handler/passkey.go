package handler

import (
	"encoding/json"
	"errors"
	"log"
	"net/http"

	appMiddleware "job-tracker-backend/internal/middleware"
	"job-tracker-backend/internal/service"
	appErrors "job-tracker-backend/pkg/errors"
	"job-tracker-backend/pkg/response"

	"github.com/go-chi/chi/v5"
)

// maxPasskeyBody bounds a ceremony's JSON; a real response is a few KB.
const maxPasskeyBody = 64 << 10

type PasskeyHandler struct {
	service *service.PasskeyService
}

func NewPasskeyHandler(svc *service.PasskeyService) *PasskeyHandler {
	return &PasskeyHandler{service: svc}
}

// LoginRoutes are public: they are how a signed-out user signs in.
func (h *PasskeyHandler) LoginRoutes() http.Handler {
	r := chi.NewRouter()
	r.Post("/begin", h.BeginLogin)
	r.Post("/finish", h.FinishLogin)
	return r
}

// Routes manage the signed-in user's passkeys.
func (h *PasskeyHandler) Routes() http.Handler {
	r := chi.NewRouter()
	r.Get("/", h.List)
	r.Post("/register/begin", h.BeginRegistration)
	r.Post("/register/finish", h.FinishRegistration)
	r.Delete("/{id}", h.Delete)
	return r
}

// finishRequest carries the browser's credential back with the ID Begin gave.
// Credential is the PublicKeyCredential as JSON, passed to the library as-is.
type finishRequest struct {
	CeremonyID string          `json:"ceremony_id"`
	Name       string          `json:"name"`
	Credential json.RawMessage `json:"credential"`
}

func (h *PasskeyHandler) BeginLogin(w http.ResponseWriter, r *http.Request) {
	c, err := h.service.BeginLogin()
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, response.Success(c))
}

func (h *PasskeyHandler) FinishLogin(w http.ResponseWriter, r *http.Request) {
	req, ok := decodeFinish(w, r)
	if !ok {
		return
	}
	resp, err := h.service.FinishLogin(req.CeremonyID, req.Credential)
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, response.Success(resp))
}

func (h *PasskeyHandler) List(w http.ResponseWriter, r *http.Request) {
	keys, err := h.service.List(appMiddleware.UserIDFromContext(r.Context()))
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, response.Success(keys))
}

func (h *PasskeyHandler) BeginRegistration(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	c, err := h.service.BeginRegistration(appMiddleware.UserIDFromContext(ctx), appMiddleware.SignedInAtFromContext(ctx))
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, response.Success(c))
}

func (h *PasskeyHandler) FinishRegistration(w http.ResponseWriter, r *http.Request) {
	req, ok := decodeFinish(w, r)
	if !ok {
		return
	}
	ctx := r.Context()
	p, err := h.service.FinishRegistration(appMiddleware.UserIDFromContext(ctx), appMiddleware.SignedInAtFromContext(ctx),
		req.CeremonyID, req.Name, req.Credential)
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusCreated, response.Success(p))
}

func (h *PasskeyHandler) Delete(w http.ResponseWriter, r *http.Request) {
	err := h.service.Delete(appMiddleware.UserIDFromContext(r.Context()), chi.URLParam(r, "id"))
	if err != nil {
		h.fail(w, err)
		return
	}
	writeJSON(w, http.StatusOK, response.SuccessMessage("passkey deleted"))
}

func decodeFinish(w http.ResponseWriter, r *http.Request) (*finishRequest, bool) {
	var req finishRequest
	if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, maxPasskeyBody)).Decode(&req); err != nil ||
		req.CeremonyID == "" || len(req.Credential) == 0 {
		writeJSON(w, http.StatusBadRequest, response.Error("invalid_request"))
		return nil, false
	}
	return &req, true
}

// fail answers with a short error code the frontend maps to a message. None is
// 401: the frontend treats a 401 as "your session ended" and reloads /login,
// which would wipe the message off a failed sign-in.
func (h *PasskeyHandler) fail(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, service.ErrCeremonyExpired):
		writeJSON(w, http.StatusBadRequest, response.Error("expired"))
	case errors.Is(err, service.ErrPasskeyRejected):
		log.Printf("passkey: %v", err)
		writeJSON(w, http.StatusBadRequest, response.Error("rejected"))
	case errors.Is(err, service.ErrReauthRequired):
		writeJSON(w, http.StatusForbidden, response.Error("reauth_required"))
	case errors.Is(err, service.ErrEmailNotAllowed):
		writeJSON(w, http.StatusForbidden, response.Error("not_allowed"))
	case errors.Is(err, service.ErrBusy):
		writeJSON(w, http.StatusServiceUnavailable, response.Error("busy"))
	case errors.Is(err, appErrors.ErrNotFound):
		writeJSON(w, http.StatusNotFound, response.Error("not_found"))
	default:
		log.Printf("passkey: %v", err)
		writeJSON(w, http.StatusInternalServerError, response.Error("failed"))
	}
}

func writeJSON(w http.ResponseWriter, status int, body response.Response) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(status)
	json.NewEncoder(w).Encode(body)
}
