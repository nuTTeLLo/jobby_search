package service

import (
	"bytes"
	"encoding/json"
	"errors"
	"testing"
	"time"

	"job-tracker-backend/internal/auth"
	"job-tracker-backend/internal/domain"
	appErrors "job-tracker-backend/pkg/errors"

	"github.com/descope/virtualwebauthn"
)

type fakePasskeys struct {
	keys []*domain.Passkey
	// beforeRecordUse runs just before a sign-in writes back, standing in for
	// a concurrent request that lands between the lookup and the write.
	beforeRecordUse func()
}

func (f *fakePasskeys) Create(p *domain.Passkey) error {
	for _, k := range f.keys {
		if bytes.Equal(k.CredentialID, p.CredentialID) {
			return appErrors.ErrAlreadyExists
		}
	}
	p.ID = "pk-" + string(rune('a'+len(f.keys)))
	p.CreatedAt = time.Now()
	f.keys = append(f.keys, p)
	return nil
}

func (f *fakePasskeys) ListByUser(userID string) ([]domain.Passkey, error) {
	var out []domain.Passkey
	for _, k := range f.keys {
		if k.UserID == userID {
			out = append(out, *k)
		}
	}
	return out, nil
}

func (f *fakePasskeys) GetByCredentialID(id []byte) (*domain.Passkey, error) {
	for _, k := range f.keys {
		if bytes.Equal(k.CredentialID, id) {
			return k, nil
		}
	}
	return nil, appErrors.ErrNotFound
}

func (f *fakePasskeys) RecordUse(id string, oldRecord, record []byte, synced bool, at time.Time) error {
	if f.beforeRecordUse != nil {
		f.beforeRecordUse()
	}
	for _, k := range f.keys {
		if k.ID == id && bytes.Equal(k.Record, oldRecord) {
			k.Record, k.Synced, k.LastUsedAt = record, synced, &at
			return nil
		}
	}
	return appErrors.ErrNotFound
}

func (f *fakePasskeys) Delete(userID, id string) error {
	for i, k := range f.keys {
		if k.ID == id && k.UserID == userID {
			f.keys = append(f.keys[:i], f.keys[i+1:]...)
			return nil
		}
	}
	return appErrors.ErrNotFound
}

var testRP = virtualwebauthn.RelyingParty{Name: "Job Tracker", ID: "tracker.example", Origin: "https://tracker.example"}

type passkeyFixture struct {
	svc   *PasskeyService
	keys  *fakePasskeys
	users *fakeUsers
}

func newPasskeyFixture(t *testing.T, allowed ...string) *passkeyFixture {
	t.Helper()
	wa, err := auth.NewWebAuthn("https://tracker.example/some/path")
	if err != nil {
		t.Fatal(err)
	}
	users := &fakeUsers{byEmail: map[string]*domain.User{
		"owner@example.com": {ID: "user-owner", Email: "owner@example.com"},
		"other@example.com": {ID: "user-other", Email: "other@example.com"},
	}}
	if allowed == nil {
		allowed = []string{"owner@example.com", "other@example.com"}
	}
	keys := &fakePasskeys{}
	sessions := NewAuthService(users, nil, allowed, "secret", time.Hour)
	return &passkeyFixture{svc: NewPasskeyService(wa, users, keys, sessions), keys: keys, users: users}
}

func optionsJSON(t *testing.T, c *Ceremony) string {
	t.Helper()
	b, err := json.Marshal(c.Options)
	if err != nil {
		t.Fatal(err)
	}
	return string(b)
}

// register runs a full registration for userID with a fresh virtual
// authenticator holding a fresh credential, and returns both.
func (f *passkeyFixture) register(t *testing.T, userID string) (virtualwebauthn.Authenticator, virtualwebauthn.Credential) {
	t.Helper()
	authr := virtualwebauthn.NewAuthenticatorWithOptions(virtualwebauthn.AuthenticatorOptions{UserHandle: []byte(userID)})
	cred := virtualwebauthn.NewCredential(virtualwebauthn.KeyTypeEC2)

	c, err := f.svc.BeginRegistration(userID, time.Now())
	if err != nil {
		t.Fatal(err)
	}
	opts, err := virtualwebauthn.ParseAttestationOptions(optionsJSON(t, c))
	if err != nil {
		t.Fatal(err)
	}
	resp := virtualwebauthn.CreateAttestationResponse(testRP, authr, cred, *opts)
	if _, err := f.svc.FinishRegistration(userID, time.Now(), c.ID, "  My laptop  ", []byte(resp)); err != nil {
		t.Fatalf("FinishRegistration: %v", err)
	}
	authr.AddCredential(cred)
	return authr, cred
}

// assert starts a sign-in and answers it with cred from authr, signed by rp.
func (f *passkeyFixture) assert(t *testing.T, rp virtualwebauthn.RelyingParty, authr virtualwebauthn.Authenticator, cred virtualwebauthn.Credential) (string, string) {
	t.Helper()
	c, err := f.svc.BeginLogin()
	if err != nil {
		t.Fatal(err)
	}
	opts, err := virtualwebauthn.ParseAssertionOptions(optionsJSON(t, c))
	if err != nil {
		t.Fatal(err)
	}
	if len(opts.AllowCredentials) != 0 {
		t.Fatal("a discoverable sign-in must not name credentials")
	}
	return c.ID, virtualwebauthn.CreateAssertionResponse(rp, authr, cred, *opts)
}

func TestPasskeyRegisterThenSignIn(t *testing.T) {
	f := newPasskeyFixture(t)
	authr, cred := f.register(t, "user-owner")

	if len(f.keys.keys) != 1 || f.keys.keys[0].Name != "My laptop" || f.keys.keys[0].UserID != "user-owner" {
		t.Fatalf("stored = %+v", f.keys.keys)
	}

	cred.Counter = 1
	id, resp := f.assert(t, testRP, authr, cred)
	got, err := f.svc.FinishLogin(id, []byte(resp))
	if err != nil {
		t.Fatalf("FinishLogin: %v", err)
	}
	if got.User.ID != "user-owner" || got.Token == "" {
		t.Fatalf("auth = %+v", got)
	}
	claims, err := auth.ValidateToken(got.Token, "secret")
	if err != nil || claims.UserID != "user-owner" {
		t.Fatalf("token claims = %+v, %v", claims, err)
	}
	if f.keys.keys[0].LastUsedAt == nil {
		t.Error("last_used_at not stamped")
	}

	// The ceremony is single use: replaying the same response fails.
	if _, err := f.svc.FinishLogin(id, []byte(resp)); !errors.Is(err, ErrCeremonyExpired) {
		t.Errorf("replay err = %v, want ErrCeremonyExpired", err)
	}
}

func TestPasskeySignInRechecksAllowList(t *testing.T) {
	f := newPasskeyFixture(t)
	authr, cred := f.register(t, "user-owner")

	// Same users and passkeys, but owner has since come off ALLOWED_EMAILS.
	f.svc.sessions = NewAuthService(f.users, nil, []string{"other@example.com"}, "secret", time.Hour)

	id, resp := f.assert(t, testRP, authr, cred)
	if _, err := f.svc.FinishLogin(id, []byte(resp)); !errors.Is(err, ErrEmailNotAllowed) {
		t.Fatalf("err = %v, want ErrEmailNotAllowed", err)
	}
}

func TestPasskeySignInRejects(t *testing.T) {
	cases := []struct {
		name   string
		tamper func(f *passkeyFixture, authr *virtualwebauthn.Authenticator, cred *virtualwebauthn.Credential, rp *virtualwebauthn.RelyingParty)
	}{
		{"wrong origin", func(_ *passkeyFixture, _ *virtualwebauthn.Authenticator, _ *virtualwebauthn.Credential, rp *virtualwebauthn.RelyingParty) {
			rp.Origin = "https://evil.example"
		}},
		{"wrong rp id", func(_ *passkeyFixture, _ *virtualwebauthn.Authenticator, _ *virtualwebauthn.Credential, rp *virtualwebauthn.RelyingParty) {
			rp.ID = "evil.example"
		}},
		{"user not verified", func(_ *passkeyFixture, a *virtualwebauthn.Authenticator, _ *virtualwebauthn.Credential, _ *virtualwebauthn.RelyingParty) {
			a.Options.UserNotVerified = true
		}},
		{"user handle of another user", func(_ *passkeyFixture, a *virtualwebauthn.Authenticator, _ *virtualwebauthn.Credential, _ *virtualwebauthn.RelyingParty) {
			a.Options.UserHandle = []byte("user-other")
		}},
		{"unknown credential", func(_ *passkeyFixture, _ *virtualwebauthn.Authenticator, c *virtualwebauthn.Credential, _ *virtualwebauthn.RelyingParty) {
			*c = virtualwebauthn.NewCredential(virtualwebauthn.KeyTypeEC2)
		}},
		{"deleted passkey", func(f *passkeyFixture, _ *virtualwebauthn.Authenticator, _ *virtualwebauthn.Credential, _ *virtualwebauthn.RelyingParty) {
			f.keys.keys = nil
		}},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			f := newPasskeyFixture(t)
			authr, cred := f.register(t, "user-owner")
			rp := testRP
			tc.tamper(f, &authr, &cred, &rp)

			id, resp := f.assert(t, rp, authr, cred)
			if _, err := f.svc.FinishLogin(id, []byte(resp)); !errors.Is(err, ErrPasskeyRejected) {
				t.Fatalf("err = %v, want ErrPasskeyRejected", err)
			}
		})
	}
}

// A sign-in whose passkey changes or disappears after it was checked must not
// write back an older counter or hand out a session for a revoked key.
func TestPasskeySignInLosesRaceSafely(t *testing.T) {
	cases := map[string]func(f *passkeyFixture){
		"deleted meanwhile": func(f *passkeyFixture) { f.keys.keys = nil },
		"counter moved meanwhile": func(f *passkeyFixture) {
			f.keys.keys[0].Record = append([]byte(nil), "newer record"...)
		},
	}
	for name, interfere := range cases {
		t.Run(name, func(t *testing.T) {
			f := newPasskeyFixture(t)
			authr, cred := f.register(t, "user-owner")
			f.keys.beforeRecordUse = func() { interfere(f) }

			cred.Counter = 1
			id, resp := f.assert(t, testRP, authr, cred)
			got, err := f.svc.FinishLogin(id, []byte(resp))
			if !errors.Is(err, ErrPasskeyRejected) || got != nil {
				t.Fatalf("got %+v, err = %v, want ErrPasskeyRejected", got, err)
			}
		})
	}
}

// An authenticator with a real counter that goes backwards may be a clone.
func TestPasskeySignInRejectsCounterRegression(t *testing.T) {
	f := newPasskeyFixture(t)
	authr, cred := f.register(t, "user-owner")

	cred.Counter = 5
	id, resp := f.assert(t, testRP, authr, cred)
	if _, err := f.svc.FinishLogin(id, []byte(resp)); err != nil {
		t.Fatalf("first sign-in: %v", err)
	}

	cred.Counter = 3
	id, resp = f.assert(t, testRP, authr, cred)
	if _, err := f.svc.FinishLogin(id, []byte(resp)); !errors.Is(err, ErrPasskeyRejected) {
		t.Fatalf("err = %v, want ErrPasskeyRejected", err)
	}
}

func TestPasskeyCeremoniesDontCross(t *testing.T) {
	f := newPasskeyFixture(t)

	// A registration begun by one user can't be finished by another.
	reg, err := f.svc.BeginRegistration("user-owner", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	if _, err := f.svc.FinishRegistration("user-other", time.Now(), reg.ID, "", []byte("{}")); !errors.Is(err, ErrCeremonyExpired) {
		t.Errorf("cross-user finish err = %v", err)
	}

	// Nor can a registration ceremony be spent on a sign-in.
	reg, _ = f.svc.BeginRegistration("user-owner", time.Now())
	if _, err := f.svc.FinishLogin(reg.ID, []byte("{}")); !errors.Is(err, ErrCeremonyExpired) {
		t.Errorf("register-as-login err = %v", err)
	}

	// Nor a sign-in ceremony on a registration.
	login, _ := f.svc.BeginLogin()
	if _, err := f.svc.FinishRegistration("user-owner", time.Now(), login.ID, "", []byte("{}")); !errors.Is(err, ErrCeremonyExpired) {
		t.Errorf("login-as-register err = %v", err)
	}
}

func TestPasskeyRegisterExcludesExistingCredentials(t *testing.T) {
	f := newPasskeyFixture(t)
	authr, cred := f.register(t, "user-owner")

	c, err := f.svc.BeginRegistration("user-owner", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	opts, err := virtualwebauthn.ParseAttestationOptions(optionsJSON(t, c))
	if err != nil {
		t.Fatal(err)
	}
	if !cred.IsExcludedForAttestation(*opts) {
		t.Error("an already registered credential should be excluded")
	}
	_ = authr
}

// Adding a passkey needs a session from the last few minutes, checked at both
// ends of the ceremony; signing in with one doesn't.
func TestPasskeyRegistrationNeedsRecentSignIn(t *testing.T) {
	f := newPasskeyFixture(t)

	for name, at := range map[string]time.Time{
		"old session":   time.Now().Add(-recentSignIn - time.Minute),
		"no issue time": {},
	} {
		if _, err := f.svc.BeginRegistration("user-owner", at); !errors.Is(err, ErrReauthRequired) {
			t.Errorf("%s: begin err = %v, want ErrReauthRequired", name, err)
		}
	}

	// A ceremony begun in time can't be finished once the session has aged out.
	c, err := f.svc.BeginRegistration("user-owner", time.Now())
	if err != nil {
		t.Fatal(err)
	}
	stale := time.Now().Add(-recentSignIn - time.Second)
	if _, err := f.svc.FinishRegistration("user-owner", stale, c.ID, "", []byte("{}")); !errors.Is(err, ErrReauthRequired) {
		t.Errorf("finish err = %v, want ErrReauthRequired", err)
	}
	if len(f.keys.keys) != 0 {
		t.Errorf("stored %d passkeys", len(f.keys.keys))
	}
}

func TestCeremonyStoreExpiryAndCap(t *testing.T) {
	now := time.Unix(0, 0)
	cs := newCeremonyStore(time.Minute, 2, func() time.Time { return now })

	a, _ := cs.put(ceremony{})
	if _, err := cs.put(ceremony{}); err != nil {
		t.Fatal(err)
	}
	if _, err := cs.put(ceremony{}); !errors.Is(err, ErrBusy) {
		t.Fatalf("over cap err = %v, want ErrBusy", err)
	}

	now = now.Add(2 * time.Minute)
	if _, ok := cs.take(a); ok {
		t.Error("expired ceremony was returned")
	}
	// Expired entries are pruned, making room again.
	if _, err := cs.put(ceremony{}); err != nil {
		t.Fatalf("after expiry err = %v", err)
	}
}

func TestPasskeyName(t *testing.T) {
	if got := passkeyName("   "); got != "Passkey" {
		t.Errorf("blank = %q", got)
	}
	long := ""
	for range domain.MaxPasskeyNameLength + 10 {
		long += "é"
	}
	if got := []rune(passkeyName(long)); len(got) != domain.MaxPasskeyNameLength {
		t.Errorf("long name has %d runes", len(got))
	}
}
