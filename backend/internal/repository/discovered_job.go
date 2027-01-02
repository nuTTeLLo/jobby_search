package repository

import (
	"fmt"
	"time"

	"job-tracker-backend/internal/domain"
	appErrors "job-tracker-backend/pkg/errors"

	"gorm.io/gorm"
	"gorm.io/gorm/clause"
)

type DiscoveredJobRepository struct {
	db *gorm.DB
}

func NewDiscoveredJobRepository(db *gorm.DB) *DiscoveredJobRepository {
	return &DiscoveredJobRepository{db: db}
}

// GetRecent returns the retained window, newest first. Dismissed rows are hidden
// unless asked for.
func (r *DiscoveredJobRepository) GetRecent(userID string, includeDismissed bool, since time.Time) ([]domain.DiscoveredJob, error) {
	var jobs []domain.DiscoveredJob
	query := r.db.Model(&domain.DiscoveredJob{}).
		Where("user_id = ? AND discovered_at >= ?", userID, since)

	if !includeDismissed {
		query = query.Where("dismissed = ?", false)
	}

	if err := query.Order("discovered_at DESC, company_name ASC").Find(&jobs).Error; err != nil {
		return nil, err
	}
	return jobs, nil
}

// FindUnscored returns the retained, undismissed postings that have no fit, or
// whose fit predates profileSavedAt (nil when there is no saved profile).
func (r *DiscoveredJobRepository) FindUnscored(userID string, since time.Time, profileSavedAt *time.Time) ([]domain.DiscoveredJob, error) {
	query := r.db.Where("user_id = ? AND discovered_at >= ? AND dismissed = ?", userID, since, false)
	if profileSavedAt != nil {
		query = query.Where("fit_score IS NULL OR fit_scored_at < ?", *profileSavedAt)
	} else {
		query = query.Where("fit_score IS NULL")
	}

	var jobs []domain.DiscoveredJob
	if err := query.Order("discovered_at DESC, company_name ASC").Find(&jobs).Error; err != nil {
		return nil, err
	}
	return jobs, nil
}

// UpdateFieldsForUser is UpdateFields scoped to one user's rows, for writes that
// come straight from a request.
func (r *DiscoveredJobRepository) UpdateFieldsForUser(id, userID string, fields map[string]interface{}) error {
	result := r.db.Model(&domain.DiscoveredJob{}).Where("id = ? AND user_id = ?", id, userID).Updates(fields)
	if result.Error != nil {
		return result.Error
	}
	if result.RowsAffected == 0 {
		return appErrors.ErrNotFound
	}
	return nil
}

// blankDescription holds for a description of nothing but whitespace, which the scorer
// reads as none: the characters Go's strings.TrimSpace removes, as Postgres's
// [[:space:]] leaves out U+0085, U+00A0 and the other Unicode spaces. Ingest trims
// descriptions now; older rows may still hold one.
const blankDescription = "(description ~ '^[[:space:]\u0085\u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$')"

// SetFitWithoutDescription stores a fit scored with no description, but only while the
// posting still has none: a refresh that brought one meanwhile has already made it due a
// fit from its text. ErrConflict then, ErrNotFound if there is no such posting.
func (r *DiscoveredJobRepository) SetFitWithoutDescription(id, userID string, fields map[string]interface{}) error {
	result := r.db.Model(&domain.DiscoveredJob{}).
		Where("id = ? AND user_id = ? AND "+blankDescription, id, userID).Updates(fields)
	if result.Error != nil {
		return fmt.Errorf("store fit without description for %s: %w", id, result.Error)
	}
	if result.RowsAffected > 0 {
		return nil
	}
	var count int64
	if err := r.db.Model(&domain.DiscoveredJob{}).Where("id = ? AND user_id = ?", id, userID).Count(&count).Error; err != nil {
		return fmt.Errorf("look up discovered job %s: %w", id, err)
	}
	if count == 0 {
		return appErrors.ErrNotFound
	}
	return appErrors.ErrConflict
}

// FindByExternalIDs loads existing rows for this user keyed by external id, so an
// ingest can tell a create from an update without a query per posting.
func (r *DiscoveredJobRepository) FindByExternalIDs(userID string, externalIDs []string) (map[string]domain.DiscoveredJob, error) {
	existing := make(map[string]domain.DiscoveredJob)
	if len(externalIDs) == 0 {
		return existing, nil
	}

	var jobs []domain.DiscoveredJob
	if err := r.db.Where("user_id = ? AND external_id IN ?", userID, externalIDs).Find(&jobs).Error; err != nil {
		return nil, err
	}
	for _, job := range jobs {
		existing[job.ExternalID] = job
	}
	return existing, nil
}

func (r *DiscoveredJobRepository) Create(job *domain.DiscoveredJob) error {
	return r.db.Create(job).Error
}

// CreateIfAbsent inserts job unless its (user, external id) is already stored, as when
// a concurrent request inserted it first. Then it returns that row instead, for the
// caller to refresh, and created is false.
func (r *DiscoveredJobRepository) CreateIfAbsent(job *domain.DiscoveredJob) (created bool, stored *domain.DiscoveredJob, err error) {
	result := r.db.Clauses(clause.OnConflict{DoNothing: true}).Create(job)
	if result.Error != nil {
		return false, nil, fmt.Errorf("insert discovered job %s: %w", job.ExternalID, result.Error)
	}
	if result.RowsAffected > 0 {
		return true, job, nil
	}
	var existing domain.DiscoveredJob
	if err := r.db.Where("user_id = ? AND external_id = ?", job.UserID, job.ExternalID).First(&existing).Error; err != nil {
		return false, nil, fmt.Errorf("find discovered job %s stored concurrently: %w", job.ExternalID, err)
	}
	return false, &existing, nil
}

// UpdateFields refreshes the mutable columns of an existing row. Dismissed is
// deliberately not touched: re-scraping a posting must not un-dismiss it.
func (r *DiscoveredJobRepository) UpdateFields(id string, fields map[string]interface{}) error {
	return r.db.Model(&domain.DiscoveredJob{}).Where("id = ?", id).Updates(fields).Error
}

// fillableColumns are the columns a refresh may fill in on a posting a newer complete
// refresh has already written, while they are still blank there.
var fillableColumns = []string{"description", "posted_date", "location", "company_name"}

// fitColumns are a fit assessment's columns, filled in together on a posting that has
// none, or not at all, and only while the posting still has the description the
// assessment was made from.
var fitColumns = []string{"fit_score", "fit_summary", "fit_strengths", "fit_gaps", "fit_flags", "fit_model",
	"fit_scored_at", "fit_without_description"}

// refreshTarget is what RefreshIfNewer reads of a posting before writing it.
type refreshTarget struct {
	CompanyName string
	Location    string
	PostedDate  string
	HasDetails  bool
	Unscored    bool
	BlindFit    bool
	SameDetails bool
	Current     bool
}

// RefreshIfNewer applies a refresh to a posting only if no later complete refresh has
// written it (refreshed_at is unset or not after receivedAt). Only a complete refresh
// (one with the posting's details) records receivedAt: a partial one, sent from a
// search card when details couldn't be read, must not stop an earlier complete one
// still in flight from filling in what it lacked. Over a newer refresh, an older one
// only fills in description, posted date, location or company where the row still has
// none, and a fit assessment where the row has none, so what neither overwrites is
// kept. A posting no longer stored (pruned meanwhile) is an ErrNotFound. Whether it changed the row.
//
// appliedFor, when set, works out the applied-before flag for the company the row
// holds, for a refresh that carries none and so keeps the stored one. The row is
// locked from that read to the write, so the flag always matches the company it is
// stored beside, whatever other requests refresh the posting meanwhile.
func (r *DiscoveredJobRepository) RefreshIfNewer(id string, receivedAt time.Time, fields map[string]interface{}, complete bool, appliedFor func(company string) bool) (bool, error) {
	wrote := false
	err := r.db.Transaction(func(tx *gorm.DB) error {
		var row refreshTarget
		description, _ := fields["description"].(string)
		// A description of whitespace alone counts as none, as it does to the scorer
		// (older rows may hold one: ingest trims them now).
		found := tx.Raw(`SELECT company_name, location, posted_date, NOT `+blankDescription+` AS has_details,
				fit_score IS NULL AS unscored, COALESCE(fit_without_description, `+blankDescription+`) AS blind_fit,
				(? <> '' AND description = ?) AS same_details,
				(refreshed_at IS NULL OR refreshed_at <= ?) AS current
			FROM discovered_jobs WHERE id = ? FOR UPDATE`, description, description, receivedAt, id).Scan(&row)
		if found.Error != nil {
			return found.Error
		}
		if found.RowsAffected == 0 {
			return appErrors.ErrNotFound
		}
		update := fields
		if row.Current {
			if complete {
				update["refreshed_at"] = receivedAt
			}
			if appliedFor != nil {
				update["applied_before"] = appliedFor(row.CompanyName)
			}
		} else {
			blank := map[string]bool{"description": !row.HasDetails, "posted_date": row.PostedDate == "",
				"location": row.Location == "", "company_name": row.CompanyName == ""}
			update = map[string]interface{}{}
			for _, column := range fillableColumns {
				if value, ok := fields[column]; ok && blank[column] {
					update[column] = value
				}
			}
			// A fit fills in only beside the details it assessed: over different ones it
			// would mark the newer posting scored without anyone having read it.
			if _, ok := fields["fit_score"]; ok && row.Unscored && row.SameDetails {
				for _, column := range fitColumns {
					update[column] = fields[column]
				}
			}
			// The flag belongs with the company it was worked out for.
			if _, ok := update["company_name"]; ok {
				update["applied_before"] = fields["applied_before"]
			}
			if len(update) == 0 {
				return nil
			}
		}
		clearBlindFit(update, row)
		result := tx.Model(&domain.DiscoveredJob{}).Where("id = ?", id).Updates(update)
		wrote = result.RowsAffected > 0
		return result.Error
	})
	if err != nil {
		return false, fmt.Errorf("refresh discovered job %s: %w", id, err)
	}
	return wrote, nil
}

// clearBlindFit clears a fit scored while the posting had no description (the scorer
// then judges the title alone, and scores no higher than 3) once this refresh brings the
// posting's first description and no fit of its own: the next fit sweep, which takes
// unscored postings, then scores it from its text.
//
// Only a fit recorded as scored without a description is cleared: a copy of a role with
// no description of its own can carry a fit scored from another copy's text, which
// stands. (A fit from before that was recorded counts as blind when the posting has no
// description.)
func clearBlindFit(update map[string]interface{}, row refreshTarget) {
	if row.HasDetails || row.Unscored || !row.BlindFit {
		return
	}
	if description, _ := update["description"].(string); description == "" {
		return
	}
	if _, ok := update["fit_score"]; ok {
		return
	}
	update["fit_score"] = nil
	update["fit_summary"] = ""
	update["fit_strengths"] = domain.StringList{}
	update["fit_gaps"] = domain.StringList{}
	update["fit_flags"] = domain.StringList{}
	update["fit_model"] = ""
	update["fit_scored_at"] = nil
	update["fit_without_description"] = nil
}

func (r *DiscoveredJobRepository) Dismiss(id, userID string) (*domain.DiscoveredJob, error) {
	result := r.db.Model(&domain.DiscoveredJob{}).
		Where("id = ? AND user_id = ?", id, userID).
		Update("dismissed", true)
	if result.Error != nil {
		return nil, result.Error
	}
	if result.RowsAffected == 0 {
		return nil, appErrors.ErrNotFound
	}

	var job domain.DiscoveredJob
	if err := r.db.Where("id = ? AND user_id = ?", id, userID).First(&job).Error; err != nil {
		return nil, err
	}
	return &job, nil
}

// PruneOlderThan enforces the rolling retention window and reports how many rows
// it removed.
func (r *DiscoveredJobRepository) PruneOlderThan(userID string, cutoff time.Time) (int, error) {
	result := r.db.Where("user_id = ? AND discovered_at < ?", userID, cutoff).
		Delete(&domain.DiscoveredJob{})
	if result.Error != nil {
		return 0, result.Error
	}
	return int(result.RowsAffected), nil
}

// CompaniesForUser returns every company the user has an actual tracked job for.
// Used to flag discovered postings from places already applied to.
func (r *DiscoveredJobRepository) CompaniesForUser(userID string) ([]string, error) {
	var companies []string
	if err := r.db.Model(&domain.Job{}).
		Where("user_id = ? AND company_name <> ''", userID).
		Distinct().
		Pluck("company_name", &companies).Error; err != nil {
		return nil, err
	}
	return companies, nil
}

// AppliedJob is one application the user actually sent, as named on their tracked
// jobs. RejectedAt is nil unless the application currently stands rejected.
type AppliedJob struct {
	CompanyName string
	AppliedAt   time.Time
	RejectedAt  *time.Time
}

// AppliedJobs lists the user's applications. Jobs at new, viewed or shortlisted are
// left out unless applied_at shows they were applied to before reaching that status,
// such as an application later moved to shortlisted. Rejected jobs that predate applied_at have
// none, so created_at stands in for it; the two fall on the same day for jobs that
// have both.
func (r *DiscoveredJobRepository) AppliedJobs(userID string) ([]AppliedJob, error) {
	var rows []AppliedJob
	if err := r.db.Model(&domain.Job{}).
		Select("company_name, COALESCE(applied_at, created_at) AS applied_at, rejected_at").
		Where("user_id = ? AND company_name <> '' AND (applied_at IS NOT NULL OR status NOT IN ?)", userID, []domain.JobStatus{
			domain.StatusNew, domain.StatusViewed, domain.StatusShortlisted,
		}).
		Scan(&rows).Error; err != nil {
		return nil, err
	}
	return rows, nil
}
