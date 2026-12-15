package service

import (
	"crypto/rand"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"
	"unicode/utf8"

	"job-tracker-backend/internal/domain"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"
)

var (
	// ErrCeremonyExpired means the finish step named no ceremony this server
	// started, or one that has already been used or has timed out.
	ErrCeremonyExpired = errors.New("passkey request expired")
	// ErrPasskeyRejected means the browser's response did not verify.
	ErrPasskeyRejected = errors.New("passkey not accepted")
	// ErrBusy means too many sign-ins are half finished to start another.
	ErrBusy = errors.New("too many passkey requests in progress")
)

const (
	ceremonyTTL = 5 * time.Minute
	// maxCeremonies bounds memory: anyone can start a sign-in, and each one
	// is held until it finishes or times out.
	maxCeremonies = 1000
)

type passkeyStore interface {
	Create(p *domain.Passkey) error
	ListByUser(userID string) ([]domain.Passkey, error)
	GetByCredentialID(credentialID []byte) (*domain.Passkey, error)
	RecordUse(id string, record []byte, synced bool, at time.Time) error
	Delete(userID, id string) error
}

type userByID interface {
	GetByID(id string) (*domain.User, error)
}

type sessionIssuer interface {
	SignIn(user *domain.User) (*domain.AuthResponse, error)
}

// PasskeyService registers passkeys for signed-in users and signs users in
// with them. Each of those is a two-step ceremony: Begin returns a challenge
// for the browser, Finish checks the authenticator signed it.
type PasskeyService struct {
	wa         *webauthn.WebAuthn
	users      userByID
	keys       passkeyStore
	sessions   sessionIssuer
	ceremonies *ceremonyStore
	now        func() time.Time
}

func NewPasskeyService(wa *webauthn.WebAuthn, users userByID, keys passkeyStore, sessions sessionIssuer) *PasskeyService {
	return &PasskeyService{
		wa:         wa,
		users:      users,
		keys:       keys,
		sessions:   sessions,
		ceremonies: newCeremonyStore(ceremonyTTL, maxCeremonies, time.Now),
		now:        time.Now,
	}
}

// Ceremony is what Begin hands the browser: the options for
// navigator.credentials, and an ID to send back with the response.
type Ceremony struct {
	ID      string `json:"ceremony_id"`
	Options any    `json:"options"`
}

func (s *PasskeyService) BeginRegistration(userID string) (*Ceremony, error) {
	pu, err := s.loadUser(userID)
	if err != nil {
		return nil, err
	}
	// Exclusions stop the same authenticator registering twice.
	creation, session, err := s.wa.BeginRegistration(pu,
		webauthn.WithExclusions(webauthn.Credentials(pu.creds).CredentialDescriptors()))
	if err != nil {
		return nil, fmt.Errorf("begin registration: %w", err)
	}
	id, err := s.ceremonies.put(ceremony{session: *session, userID: userID, register: true})
	if err != nil {
		return nil, err
	}
	return &Ceremony{ID: id, Options: creation.Response}, nil
}

// FinishRegistration verifies the new credential and saves it under name.
func (s *PasskeyService) FinishRegistration(userID, ceremonyID, name string, response []byte) (*domain.Passkey, error) {
	c, ok := s.ceremonies.take(ceremonyID)
	if !ok || !c.register || c.userID != userID {
		return nil, ErrCeremonyExpired
	}
	parsed, err := protocol.ParseCredentialCreationResponseBytes(response)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPasskeyRejected, err)
	}
	pu, err := s.loadUser(userID)
	if err != nil {
		return nil, err
	}
	cred, err := s.wa.CreateCredential(pu, c.session, parsed)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPasskeyRejected, err)
	}
	record, err := cred.MarshalMsg(nil)
	if err != nil {
		return nil, fmt.Errorf("encode credential: %w", err)
	}
	p := &domain.Passkey{
		UserID:       userID,
		CredentialID: cred.ID,
		Name:         passkeyName(name),
		Record:       record,
		Synced:       cred.Flags.BackupState,
	}
	if err := s.keys.Create(p); err != nil {
		return nil, fmt.Errorf("save passkey: %w", err)
	}
	return p, nil
}

// BeginLogin starts a sign-in without asking who is signing in: the browser
// offers whichever passkeys it holds for this site, and the one chosen says.
func (s *PasskeyService) BeginLogin() (*Ceremony, error) {
	assertion, session, err := s.wa.BeginDiscoverableLogin(
		webauthn.WithUserVerification(protocol.VerificationRequired))
	if err != nil {
		return nil, fmt.Errorf("begin login: %w", err)
	}
	id, err := s.ceremonies.put(ceremony{session: *session})
	if err != nil {
		return nil, err
	}
	return &Ceremony{ID: id, Options: assertion.Response}, nil
}

// FinishLogin verifies the signed challenge and, if the passkey's owner is
// still allowed in, returns a session exactly like an OAuth sign-in's.
func (s *PasskeyService) FinishLogin(ceremonyID string, response []byte) (*domain.AuthResponse, error) {
	c, ok := s.ceremonies.take(ceremonyID)
	if !ok || c.register {
		return nil, ErrCeremonyExpired
	}
	parsed, err := protocol.ParseCredentialRequestResponseBytes(response)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPasskeyRejected, err)
	}

	var (
		key   *domain.Passkey
		owner *domain.User
	)
	findOwner := func(rawID, userHandle []byte) (webauthn.User, error) {
		p, err := s.keys.GetByCredentialID(rawID)
		if err != nil {
			return nil, fmt.Errorf("credential lookup: %w", err)
		}
		// The user handle is the user ID we registered the passkey with.
		if string(userHandle) != p.UserID {
			return nil, errors.New("user handle does not match the credential's owner")
		}
		pu, err := s.loadUser(p.UserID)
		if err != nil {
			return nil, err
		}
		key, owner = p, pu.user
		return pu, nil
	}
	_, cred, err := s.wa.ValidatePasskeyLogin(findOwner, c.session, parsed)
	if err != nil {
		return nil, fmt.Errorf("%w: %v", ErrPasskeyRejected, err)
	}
	// A signature counter that went backwards means two copies of the private
	// key may be in use. Synced passkeys report 0 every time, which is not that.
	if cred.Authenticator.CloneWarning {
		return nil, fmt.Errorf("%w: signature counter went backwards (cloned authenticator?)", ErrPasskeyRejected)
	}

	resp, err := s.sessions.SignIn(owner)
	if err != nil {
		return nil, err
	}
	record, err := cred.MarshalMsg(nil)
	if err != nil {
		return nil, fmt.Errorf("encode credential: %w", err)
	}
	// The new counter must be stored, or the next sign-in can't detect a clone.
	if err := s.keys.RecordUse(key.ID, record, cred.Flags.BackupState, s.now()); err != nil {
		return nil, fmt.Errorf("record passkey use: %w", err)
	}
	return resp, nil
}

func (s *PasskeyService) List(userID string) ([]domain.Passkey, error) {
	keys, err := s.keys.ListByUser(userID)
	if keys == nil {
		keys = []domain.Passkey{}
	}
	return keys, err
}

func (s *PasskeyService) Delete(userID, id string) error {
	return s.keys.Delete(userID, id)
}

func (s *PasskeyService) loadUser(userID string) (*passkeyUser, error) {
	user, err := s.users.GetByID(userID)
	if err != nil {
		return nil, err
	}
	keys, err := s.keys.ListByUser(userID)
	if err != nil {
		return nil, err
	}
	creds := make([]webauthn.Credential, 0, len(keys))
	for _, k := range keys {
		var c webauthn.Credential
		if _, err := c.UnmarshalMsg(k.Record); err != nil {
			return nil, fmt.Errorf("decode passkey %s: %w", k.ID, err)
		}
		creds = append(creds, c)
	}
	return &passkeyUser{user: user, creds: creds}, nil
}

func passkeyName(name string) string {
	name = strings.TrimSpace(name)
	if name == "" {
		return "Passkey"
	}
	for utf8.RuneCountInString(name) > domain.MaxPasskeyNameLength {
		_, size := utf8.DecodeLastRuneInString(name)
		name = name[:len(name)-size]
	}
	return name
}

// passkeyUser is a user as the webauthn library sees one. The user handle
// stored on each passkey is the user's ID, which identifies them on sign-in.
type passkeyUser struct {
	user  *domain.User
	creds []webauthn.Credential
}

func (u *passkeyUser) WebAuthnID() []byte                         { return []byte(u.user.ID) }
func (u *passkeyUser) WebAuthnName() string                       { return u.user.Email }
func (u *passkeyUser) WebAuthnDisplayName() string                { return u.user.Email }
func (u *passkeyUser) WebAuthnCredentials() []webauthn.Credential { return u.creds }

// ceremony is a begun registration or sign-in, kept until its finish step.
// It lives in memory: the backend runs as one pod, and a restart only
// cancels sign-ins that were mid-way.
type ceremony struct {
	session  webauthn.SessionData
	userID   string // the registering user; empty for a sign-in
	register bool
	expires  time.Time
}

type ceremonyStore struct {
	mu  sync.Mutex
	m   map[string]ceremony
	ttl time.Duration
	max int
	now func() time.Time
}

func newCeremonyStore(ttl time.Duration, max int, now func() time.Time) *ceremonyStore {
	return &ceremonyStore{m: map[string]ceremony{}, ttl: ttl, max: max, now: now}
}

func (cs *ceremonyStore) put(c ceremony) (string, error) {
	cs.mu.Lock()
	defer cs.mu.Unlock()
	now := cs.now()
	for id, old := range cs.m {
		if now.After(old.expires) {
			delete(cs.m, id)
		}
	}
	if len(cs.m) >= cs.max {
		return "", ErrBusy
	}
	c.expires = now.Add(cs.ttl)
	id := rand.Text()
	cs.m[id] = c
	return id, nil
}

// take returns a ceremony once: a second finish with the same ID fails, so a
// captured response can't be replayed.
func (cs *ceremonyStore) take(id string) (ceremony, bool) {
	cs.mu.Lock()
	defer cs.mu.Unlock()
	c, ok := cs.m[id]
	delete(cs.m, id)
	if !ok || cs.now().After(c.expires) {
		return ceremony{}, false
	}
	return c, true
}
