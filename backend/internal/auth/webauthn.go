package auth

import (
	"fmt"
	"net/url"

	"github.com/go-webauthn/webauthn/protocol"
	"github.com/go-webauthn/webauthn/webauthn"
)

// NewWebAuthn configures passkeys for the frontend at frontendURL. The browser
// creates and uses passkeys on the frontend's page, so that page's host is the
// relying party ID every passkey is bound to, and its origin is the only one a
// signed response may come from. Moving the frontend to another hostname
// orphans every passkey registered on the old one.
func NewWebAuthn(frontendURL string) (*webauthn.WebAuthn, error) {
	u, err := url.Parse(frontendURL)
	if err != nil || u.Hostname() == "" {
		return nil, fmt.Errorf("passkeys need FRONTEND_URL as an absolute URL, got %q", frontendURL)
	}
	return webauthn.New(&webauthn.Config{
		RPID:          u.Hostname(),
		RPDisplayName: "Job Tracker",
		RPOrigins:     []string{u.Scheme + "://" + u.Host},
		// A passkey is the whole sign-in, not a second factor, so it must be
		// discoverable (the browser offers it with no email typed) and the
		// authenticator must check it's really the user (PIN, Touch ID).
		AuthenticatorSelection: protocol.AuthenticatorSelection{
			ResidentKey:        protocol.ResidentKeyRequirementRequired,
			RequireResidentKey: protocol.ResidentKeyRequired(),
			UserVerification:   protocol.VerificationRequired,
		},
	})
}
