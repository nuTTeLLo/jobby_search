package repository

import (
	"errors"
	"time"

	"job-tracker-backend/internal/domain"
	appErrors "job-tracker-backend/pkg/errors"

	"gorm.io/gorm"
)

type PasskeyRepository struct {
	db *gorm.DB
}

func NewPasskeyRepository(db *gorm.DB) *PasskeyRepository {
	return &PasskeyRepository{db: db}
}

func (r *PasskeyRepository) Create(p *domain.Passkey) error {
	return r.db.Create(p).Error
}

func (r *PasskeyRepository) ListByUser(userID string) ([]domain.Passkey, error) {
	var keys []domain.Passkey
	err := r.db.Where("user_id = ?", userID).Order("created_at").Find(&keys).Error
	return keys, err
}

func (r *PasskeyRepository) GetByCredentialID(credentialID []byte) (*domain.Passkey, error) {
	var p domain.Passkey
	if err := r.db.Where("credential_id = ?", credentialID).First(&p).Error; err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, appErrors.ErrNotFound
		}
		return nil, err
	}
	return &p, nil
}

// RecordUse stores the credential as the latest sign-in left it (new sign
// counter, backup state) and stamps when it was used.
func (r *PasskeyRepository) RecordUse(id string, record []byte, synced bool, at time.Time) error {
	return r.db.Model(&domain.Passkey{}).Where("id = ?", id).
		Updates(map[string]any{"record": record, "synced": synced, "last_used_at": at}).Error
}

// Delete removes one of the user's passkeys; another user's ID is not found.
func (r *PasskeyRepository) Delete(userID, id string) error {
	res := r.db.Where("id = ? AND user_id = ?", id, userID).Delete(&domain.Passkey{})
	if res.Error != nil {
		return res.Error
	}
	if res.RowsAffected == 0 {
		return appErrors.ErrNotFound
	}
	return nil
}
