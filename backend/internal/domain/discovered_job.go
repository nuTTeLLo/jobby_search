package domain

import (
	"database/sql/driver"
	"encoding/json"
	"fmt"
	"time"

	"github.com/google/uuid"
	"gorm.io/gorm"
)

// How a posting is applied to, as advertised by the job board.
const (
	ApplyTypeEasyApply = "easy_apply"
	ApplyTypeExternal  = "external"
	ApplyTypeUnknown   = "unknown"
)

// DiscoveredRetentionDays bounds how much scrape history is kept. Discovered jobs
// are a reading surface, not a record: anything older than this is pruned on the
// next ingest.
const DiscoveredRetentionDays = 7

// DiscoveredJob is a posting surfaced by an automated scrape. It is deliberately
// separate from Job: Job means "a role I am tracking an application for", and the
// scrape must not pollute that — both the scraper's own de-duplication and the
// resume workflow ask the jobs table "have I applied at this company before?".
type DiscoveredJob struct {
	ID     string `json:"id" gorm:"primaryKey;type:varchar(36)"`
	UserID string `json:"user_id" gorm:"type:varchar(36);index;uniqueIndex:idx_discovered_user_external"`
	// ExternalID is the job board's own id (for LinkedIn, the jobPosting urn digits).
	// Unique per user so a re-scrape updates the existing row instead of duplicating it.
	ExternalID  string `json:"external_id" gorm:"type:varchar(64);uniqueIndex:idx_discovered_user_external"`
	JobTitle    string `json:"job_title" gorm:"not null;type:varchar(500)"`
	CompanyName string `json:"company_name" gorm:"type:varchar(500)"`
	Location    string `json:"location" gorm:"type:varchar(500)"`
	JobURL      string `json:"job_url" gorm:"type:varchar(2000)"`
	// ApplyURL is the employer's own application page, when the board exposes it
	// publicly (Indeed does; LinkedIn and Seek only show it after sign-in).
	ApplyURL string `json:"apply_url" gorm:"type:varchar(2000)"`
	// Description is the posting's text as scraped, kept so the fit sweep can score
	// it later. Left out of the list response, which would otherwise carry several
	// kilobytes per row that the page never shows.
	Description   string    `json:"-" gorm:"type:text"`
	Source        string    `json:"source" gorm:"type:varchar(100)"`
	PostedDate    string    `json:"posted_date" gorm:"type:varchar(20)"`
	ApplyType     string    `json:"apply_type" gorm:"type:varchar(20);default:'unknown'"`
	AppliedBefore bool      `json:"applied_before" gorm:"default:false"`
	Dismissed     bool      `json:"dismissed" gorm:"default:false;index"`
	DiscoveredAt  time.Time `json:"discovered_at" gorm:"index"`
	// RefreshedAt is when the ingest request that last wrote the posting arrived. A
	// refresh only applies over an older one, so a request that stalls and finishes
	// late can't undo a newer one.
	RefreshedAt *time.Time `json:"-"`

	// Fit is the daily scrape's assessment of the posting against the user's fit
	// profile. All nil/empty until a scrape has scored it, and left alone by later
	// ingests that do not score it again.
	FitScore     *int       `json:"fit_score"`
	FitSummary   string     `json:"fit_summary" gorm:"type:text"`
	FitStrengths StringList `json:"fit_strengths" gorm:"type:text"`
	FitGaps      StringList `json:"fit_gaps" gorm:"type:text"`
	FitFlags     StringList `json:"fit_flags" gorm:"type:text"`
	FitModel     string     `json:"fit_model" gorm:"type:varchar(100)"`
	FitScoredAt  *time.Time `json:"fit_scored_at"`
	// FitWithoutDescription records whether the fit was scored with no description (from
	// the title alone), so it can be scored again once the description arrives. Nil for a
	// fit stored before this was recorded: the posting's own lack of a description
	// stands in for it then.
	FitWithoutDescription *bool `json:"-"`

	CreatedAt time.Time `json:"created_at"`
	UpdatedAt time.Time `json:"updated_at"`

	// MatchKey is shared by postings that look like the same role on different
	// boards. Computed on read rather than stored, so the matching rule can change
	// without a backfill.
	MatchKey string `json:"match_key" gorm:"-"`
	// LastAppliedAt is when the user last applied at this company, if ever. Also
	// computed on read, so it follows applications made after the scrape.
	LastAppliedAt *time.Time `json:"last_applied_at" gorm:"-"`
	// LastRejectedAt is when that most recent application was rejected, if it was.
	// Nil when it is still live, even if an earlier one at this company was rejected.
	LastRejectedAt *time.Time `json:"last_rejected_at" gorm:"-"`
}

func (d *DiscoveredJob) BeforeCreate(tx *gorm.DB) error {
	if d.ID == "" {
		d.ID = uuid.New().String()
	}
	if d.ApplyType == "" {
		d.ApplyType = ApplyTypeUnknown
	}
	if d.DiscoveredAt.IsZero() {
		d.DiscoveredAt = time.Now()
	}
	return nil
}

// DiscoveredJobInput is one scraped posting as submitted by a scraper.
type DiscoveredJobInput struct {
	ExternalID  string `json:"external_id" binding:"required"`
	JobTitle    string `json:"job_title" binding:"required"`
	CompanyName string `json:"company_name"`
	Location    string `json:"location"`
	JobURL      string `json:"job_url"`
	ApplyURL    string `json:"apply_url"`
	Source      string `json:"source"`
	PostedDate  string `json:"posted_date"`
	ApplyType   string `json:"apply_type"`
	Description string `json:"description"`
	// Fit is optional: a scrape that did not (or could not) score the posting omits
	// it, and the stored assessment is kept.
	Fit *Fit `json:"fit"`
}

// StringList stores a list of strings as a JSON array in a text column.
type StringList []string

func (l StringList) Value() (driver.Value, error) {
	if l == nil {
		return "[]", nil
	}
	encoded, err := json.Marshal([]string(l))
	if err != nil {
		return nil, err
	}
	return string(encoded), nil
}

func (l *StringList) Scan(value interface{}) error {
	var raw []byte
	switch v := value.(type) {
	case nil:
		*l = StringList{}
		return nil
	case string:
		raw = []byte(v)
	case []byte:
		raw = v
	default:
		return fmt.Errorf("scan StringList: unsupported type %T", value)
	}
	if len(raw) == 0 {
		*l = StringList{}
		return nil
	}
	return json.Unmarshal(raw, (*[]string)(l))
}

// UnscoredDiscoveredJob is a posting waiting for the fit sweep, with what it needs to
// score it. Postings sharing a match_key are the same role, so one score serves all.
type UnscoredDiscoveredJob struct {
	ID          string `json:"id"`
	MatchKey    string `json:"match_key"`
	JobTitle    string `json:"job_title"`
	CompanyName string `json:"company_name"`
	Location    string `json:"location"`
	Source      string `json:"source"`
	JobURL      string `json:"job_url"`
	Description string `json:"description"`
}

// DiscoveredIngestInput is a whole scrape run's worth of postings.
type DiscoveredIngestInput struct {
	Jobs []DiscoveredJobInput `json:"jobs"`
}

// DiscoveredIngestResult reports what an ingest did, so a scraper's logs are
// meaningful without querying afterwards.
type DiscoveredIngestResult struct {
	Received int `json:"received"`
	Created  int `json:"created"`
	Updated  int `json:"updated"`
	Pruned   int `json:"pruned"`
}
