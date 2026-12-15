package domain

import (
	"time"

	"github.com/google/uuid"
	"gorm.io/gorm"
)

// Passkey is a WebAuthn credential a user registered for signing in.
// CredentialID is the authenticator's own ID for it, which a sign-in presents
// to say which key signed; Record is the library's whole credential (public
// key, sign counter, flags) in its own MessagePack encoding, which unlike its
// JSON keeps the raw flags byte, so nothing it needs is lost to a schema.
type Passkey struct {
	ID           string     `json:"id" gorm:"primaryKey;type:varchar(36)"`
	UserID       string     `json:"-" gorm:"index;not null;type:varchar(36)"`
	CredentialID []byte     `json:"-" gorm:"uniqueIndex;not null;type:bytea"`
	Name         string     `json:"name" gorm:"not null;type:varchar(100)"`
	Record       []byte     `json:"-" gorm:"not null;type:bytea"`
	Synced       bool       `json:"synced" gorm:"not null;default:false"`
	CreatedAt    time.Time  `json:"created_at"`
	LastUsedAt   *time.Time `json:"last_used_at"`
}

func (p *Passkey) BeforeCreate(tx *gorm.DB) error {
	if p.ID == "" {
		p.ID = uuid.New().String()
	}
	return nil
}

// MaxPasskeyNameLength caps the label a user gives a passkey.
const MaxPasskeyNameLength = 100
