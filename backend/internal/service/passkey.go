package service

import (
	"crypto/rand"
	"errors"
	"fmt"
	"strings"
	"sync"
	"time"

	"job-tracker-backend/internal/domain"
	appErrors "job-tracker-backend/pkg/errors"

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
	// ErrReauthRequired means the session is too old to add a passkey: the
	// user must sign in again first.
	ErrReauthRequired = errors.New("recent sign-in required")
)

const (
	// recentSignIn is how fresh a session must be to add a passkey. A passkey
	// outlives the session that added it, so adding one needs a recent proof
	// of identity: otherwise a stolen session token, however old, could be
	// turned into a sign-in that survives its expiry and sign-out.
	recentSignIn = 10 * time.Minute
	ceremonyTTL  = 5 * time.Minute
	// maxCeremonies bounds memory: anyone can start a sign-in, and each one
	// is held until it finishes or times out.
	maxCeremonies = 1000
)

type passkeyStore interface {
	Create(p *domain.Passkey) error
	ListByUser(userID string) ([]domain.Passkey, error)
	GetByCredentialID(credentialID []byte) (*domain.Passkey, error)
	RecordUse(id string, oldRecord, record []byte, synced bool, at time.Time) error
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

// BeginRegistration starts adding a passkey for a user whose session began at
// signedInAt.
func (s *PasskeyService) BeginRegistration(userID string, signedInAt time.Time) (*Ceremony, error) {
	if err := s.checkRecentSignIn(signedInAt); err != nil {
		return nil, err
	}
	pu, err := s.loadUser(userID)
	if err != nil {
		return nil, fmt.Errorf("load passkey user: %w", err)
	}
	// Exclusions stop the same authenticator registering twice.
	creation, session, err := s.wa.BeginRegistration(pu,
		webauthn.WithExclusions(webauthn.Credentials(pu.creds).CredentialDescriptors()))
	if err != nil {
		return nil, fmt.Errorf("begin registration: %w", err)
	}
	id, err := s.ceremonies.put(ceremony{session: *session, userID: userID, register: true})
	if err != nil {
		return nil, fmt.Errorf("hold registration: %w", err)
	}
	return &Ceremony{ID: id, Options: creation.Response}, nil
}

// FinishRegistration verifies the new credential and saves it under name.
func (s *PasskeyService) FinishRegistration(userID string, signedInAt time.Time, ceremonyID, name string, response []byte) (*domain.Passkey, error) {
	// Checked again here so the window holds for the whole ceremony, not
	// just its start.
	if err := s.checkRecentSignIn(signedInAt); err != nil {
		return nil, err
	}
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
		return nil, fmt.Errorf("load passkey user: %w", err)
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
		return nil, fmt.Errorf("hold sign-in: %w", err)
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
			return nil, fmt.Errorf("load passkey user: %w", err)
		}
		// Keep the row from the same read the library validates against: its
		// record is what RecordUse expects to replace.
		for i := range pu.keys {
			if pu.keys[i].ID == p.ID {
				key = &pu.keys[i]
			}
		}
		if key == nil {
			return nil, errors.New("credential removed during sign-in")
		}
		owner = pu.user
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
		return nil, fmt.Errorf("sign in passkey owner: %w", err)
	}
	record, err := cred.MarshalMsg(nil)
	if err != nil {
		return nil, fmt.Errorf("encode credential: %w", err)
	}
	// The new counter must be stored, or the next sign-in can't detect a
	// clone. The write only lands if the row still holds the record this
	// sign-in checked against: if a concurrent sign-in moved the counter on,
	// or the passkey was deleted meanwhile, this one fails rather than roll
	// the counter back or sign in with a revoked key.
	err = s.keys.RecordUse(key.ID, key.Record, record, cred.Flags.BackupState, s.now())
	if errors.Is(err, appErrors.ErrNotFound) {
		return nil, fmt.Errorf("%w: passkey changed or removed during sign-in", ErrPasskeyRejected)
	}
	if err != nil {
		return nil, fmt.Errorf("record passkey use: %w", err)
	}
	return resp, nil
}

func (s *PasskeyService) List(userID string) ([]domain.Passkey, error) {
	keys, err := s.keys.ListByUser(userID)
	if err != nil {
		return nil, fmt.Errorf("list passkeys: %w", err)
	}
	if keys == nil {
		keys = []domain.Passkey{}
	}
	return keys, nil
}

func (s *PasskeyService) Delete(userID, id string) error {
	if err := s.keys.Delete(userID, id); err != nil {
		return fmt.Errorf("delete passkey: %w", err)
	}
	return nil
}

func (s *PasskeyService) loadUser(userID string) (*passkeyUser, error) {
	user, err := s.users.GetByID(userID)
	if err != nil {
		return nil, fmt.Errorf("get user: %w", err)
	}
	keys, err := s.keys.ListByUser(userID)
	if err != nil {
		return nil, fmt.Errorf("list passkeys: %w", err)
	}
	creds := make([]webauthn.Credential, 0, len(keys))
	for _, k := range keys {
		var c webauthn.Credential
		if _, err := c.UnmarshalMsg(k.Record); err != nil {
			return nil, fmt.Errorf("decode passkey %s: %w", k.ID, err)
		}
		creds = append(creds, c)
	}
	return &passkeyUser{user: user, keys: keys, creds: creds}, nil
}

func (s *PasskeyService) checkRecentSignIn(signedInAt time.Time) error {
	if signedInAt.IsZero() || s.now().Sub(signedInAt) > recentSignIn {
		return ErrReauthRequired
	}
	return nil
}

func passkeyName(name string) string {
	name = strings.TrimSpace(name)
	if name == "" {
		return "Passkey"
	}
	runes := 0
	for i := range name { // i steps from rune to rune
		if runes == domain.MaxPasskeyNameLength {
			return name[:i]
		}
		runes++
	}
	return name
}

// passkeyUser is a user as the webauthn library sees one. The user handle
// stored on each passkey is the user's ID, which identifies them on sign-in.
type passkeyUser struct {
	user  *domain.User
	keys  []domain.Passkey // the rows creds were decoded from, same order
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
