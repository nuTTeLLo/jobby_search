package repository

import (
	"errors"
	"fmt"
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
	if err := r.db.Create(p).Error; err != nil {
		return fmt.Errorf("create passkey: %w", err)
	}
	return nil
}

func (r *PasskeyRepository) ListByUser(userID string) ([]domain.Passkey, error) {
	var keys []domain.Passkey
	if err := r.db.Where("user_id = ?", userID).Order("created_at").Find(&keys).Error; err != nil {
		return nil, fmt.Errorf("list passkeys: %w", err)
	}
	return keys, nil
}

func (r *PasskeyRepository) GetByCredentialID(credentialID []byte) (*domain.Passkey, error) {
	var p domain.Passkey
	if err := r.db.Where("credential_id = ?", credentialID).First(&p).Error; err != nil {
		if errors.Is(err, gorm.ErrRecordNotFound) {
			return nil, appErrors.ErrNotFound
		}
		return nil, fmt.Errorf("get passkey: %w", err)
	}
	return &p, nil
}

// RecordUse stores the credential as the latest sign-in left it (new sign
// counter, backup state) and stamps when it was used. It is a compare-and-swap
// on oldRecord, the record that sign-in verified against: ErrNotFound means
// the row changed or was deleted meanwhile, and nothing was written.
func (r *PasskeyRepository) RecordUse(id string, oldRecord, record []byte, synced bool, at time.Time) error {
	res := r.db.Model(&domain.Passkey{}).Where("id = ? AND record = ?", id, oldRecord).
		Updates(map[string]any{"record": record, "synced": synced, "last_used_at": at})
	if res.Error != nil {
		return fmt.Errorf("record passkey use: %w", res.Error)
	}
	if res.RowsAffected == 0 {
		return appErrors.ErrNotFound
	}
	return nil
}

// Delete removes one of the user's passkeys; another user's ID is not found.
func (r *PasskeyRepository) Delete(userID, id string) error {
	res := r.db.Where("id = ? AND user_id = ?", id, userID).Delete(&domain.Passkey{})
	if res.Error != nil {
		return fmt.Errorf("delete passkey: %w", res.Error)
	}
	if res.RowsAffected == 0 {
		return appErrors.ErrNotFound
	}
	return nil
}
