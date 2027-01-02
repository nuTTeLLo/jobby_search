package service

import (
	"errors"
	"fmt"
	"regexp"
	"strings"
	"time"

	"job-tracker-backend/internal/domain"
	"job-tracker-backend/internal/repository"
	appErrors "job-tracker-backend/pkg/errors"
)

type DiscoveredJobService struct {
	repo     *repository.DiscoveredJobRepository
	profiles *repository.ProfileRepository
}

func NewDiscoveredJobService(repo *repository.DiscoveredJobRepository, profiles *repository.ProfileRepository) *DiscoveredJobService {
	return &DiscoveredJobService{repo: repo, profiles: profiles}
}

var nonAlphanumeric = regexp.MustCompile(`[^a-z0-9]`)

// companyAliases maps a normalized company name to the one it is known by elsewhere,
// for brand variants no suffix rule can catch. Keys and values are normalized names.
var companyAliases = map[string]string{
	// Seek lists Allume as "Allume Energy", LinkedIn as "Allume ANZ".
	"allumeenergy": "allume",
}

// normalizeCompany makes "MYOB Group Ltd" and "myob group" compare equal, so the
// applied-before flag is not defeated by punctuation or a legal suffix.
func normalizeCompany(name string) string {
	lowered := strings.ToLower(strings.TrimSpace(name))
	for _, suffix := range []string{
		" pty ltd", " pty limited", " pty", " ltd", " limited", " inc", " incorporated",
		" group", " services", " of australia", " australia", " au",
		" australia and new zealand", " australia & new zealand", " new zealand", " anz", " nz",
	} {
		lowered = strings.TrimSuffix(lowered, suffix)
	}
	normalized := nonAlphanumeric.ReplaceAllString(lowered, "")
	if alias, ok := companyAliases[normalized]; ok {
		return alias
	}
	return normalized
}

// matchKey groups the same role scraped from different boards. The boards only
// expose the employer's apply link publicly for Indeed, so the key is company plus
// title: "Senior Full-Stack Engineer" at "Acme Pty Ltd" on Seek and "Senior Full
// Stack Engineer" at "Acme" on LinkedIn share one. A board that words the company
// differently ("CBA" vs "Commonwealth Bank") is not matched; this is best effort.
func matchKey(job *domain.DiscoveredJob) string {
	company := normalizeCompany(job.CompanyName)
	title := nonAlphanumeric.ReplaceAllString(strings.ToLower(job.JobTitle), "")
	if company == "" || title == "" {
		// Nothing reliable to match on; keep the posting on its own.
		return "id:" + job.ID
	}
	return company + "|" + title
}

// fitAssessment is a validated fit from the scraper, ready to store.
type fitAssessment struct {
	score     int
	summary   string
	strengths domain.StringList
	gaps      domain.StringList
	flags     domain.StringList
	model     string
	scoredAt  time.Time
	// withoutDescription: whether the posting was scored with no description; nil when
	// the writer did not say.
	withoutDescription *bool
}

// newFitAssessment validates a scraper's fit, returning nil when there is nothing
// to store. An out-of-range score is dropped rather than failing the ingest: the
// posting itself is still worth keeping.
func newFitAssessment(in *domain.Fit, scoredAt time.Time) *fitAssessment {
	if in == nil || in.Score < domain.MinFitScore || in.Score > domain.MaxFitScore {
		return nil
	}
	return &fitAssessment{
		score:     in.Score,
		summary:   strings.TrimSpace(in.Summary),
		strengths: cleanList(in.Strengths),
		gaps:      cleanList(in.Gaps),
		flags:     cleanList(in.Flags),
		model:     in.Model,
		scoredAt:  scoredAt,
		// The sweep says so on its writes; an ingest's fit is checked against the
		// posting it comes with, below.
		withoutDescription: in.WithoutDescription,
	}
}

func (f *fitAssessment) applyTo(job *domain.DiscoveredJob) {
	score, scoredAt := f.score, f.scoredAt
	job.FitScore = &score
	job.FitSummary = f.summary
	job.FitStrengths = f.strengths
	job.FitGaps = f.gaps
	job.FitFlags = f.flags
	job.FitModel = f.model
	job.FitScoredAt = &scoredAt
	job.FitWithoutDescription = f.withoutDescription
}

func (f *fitAssessment) addColumns(fields map[string]interface{}) {
	fields["fit_score"] = f.score
	fields["fit_summary"] = f.summary
	fields["fit_strengths"] = f.strengths
	fields["fit_gaps"] = f.gaps
	fields["fit_flags"] = f.flags
	fields["fit_model"] = f.model
	fields["fit_scored_at"] = f.scoredAt
	if f.withoutDescription != nil {
		fields["fit_without_description"] = *f.withoutDescription
	} else {
		fields["fit_without_description"] = nil
	}
}

func cleanList(items []string) domain.StringList {
	cleaned := domain.StringList{}
	for _, item := range items {
		if item = strings.TrimSpace(item); item != "" {
			cleaned = append(cleaned, item)
		}
	}
	return cleaned
}

func (s *DiscoveredJobService) retentionCutoff() time.Time {
	return time.Now().AddDate(0, 0, -domain.DiscoveredRetentionDays)
}

// GetRecent lists the retained window for the user.
func (s *DiscoveredJobService) GetRecent(userID string, includeDismissed bool) ([]domain.DiscoveredJob, error) {
	jobs, err := s.repo.GetRecent(userID, includeDismissed, s.retentionCutoff())
	if err != nil {
		return nil, err
	}
	applied, err := s.repo.AppliedJobs(userID)
	if err != nil {
		return nil, fmt.Errorf("load applications: %w", err)
	}
	latest := latestApplications(applied)

	for i := range jobs {
		jobs[i].MatchKey = matchKey(&jobs[i])
		if app, ok := latest[normalizeCompany(jobs[i].CompanyName)]; ok {
			at := app.AppliedAt
			jobs[i].LastAppliedAt = &at
			jobs[i].LastRejectedAt = app.RejectedAt
		}
	}
	return jobs, nil
}

// latestApplications keeps the most recent application per normalized company, since
// several spellings of a company can normalize to one.
func latestApplications(applied []repository.AppliedJob) map[string]repository.AppliedJob {
	latest := make(map[string]repository.AppliedJob, len(applied))
	for _, app := range applied {
		key := normalizeCompany(app.CompanyName)
		if key != "" && app.AppliedAt.After(latest[key].AppliedAt) {
			latest[key] = app
		}
	}
	return latest
}

// Unscored lists the postings the fit sweep should score: never scored, or scored
// before the fit profile was last saved.
func (s *DiscoveredJobService) Unscored(userID string) ([]domain.UnscoredDiscoveredJob, error) {
	profile, err := s.profiles.Get(userID)
	if err != nil {
		return nil, fmt.Errorf("load profile: %w", err)
	}
	jobs, err := s.repo.FindUnscored(userID, s.retentionCutoff(), profile.UpdatedAt)
	if err != nil {
		return nil, err
	}

	unscored := make([]domain.UnscoredDiscoveredJob, 0, len(jobs))
	for i := range jobs {
		job := &jobs[i]
		unscored = append(unscored, domain.UnscoredDiscoveredJob{
			ID:          job.ID,
			MatchKey:    matchKey(job),
			JobTitle:    job.JobTitle,
			CompanyName: job.CompanyName,
			Location:    job.Location,
			Source:      job.Source,
			JobURL:      job.JobURL,
			Description: job.Description,
		})
	}
	return unscored, nil
}

// SetFit stores a fit for one posting, as scored by the fit sweep.
func (s *DiscoveredJobService) SetFit(userID, id string, in *domain.Fit) error {
	fit := newFitAssessment(in, time.Now())
	if fit == nil {
		return appErrors.ErrInvalidInput
	}
	fields := map[string]interface{}{}
	fit.addColumns(fields)
	if in.WithoutDescription != nil && *in.WithoutDescription {
		return s.repo.SetFitWithoutDescription(id, userID, fields)
	}
	return s.repo.UpdateFieldsForUser(id, userID, fields)
}

func (s *DiscoveredJobService) Dismiss(userID, id string) (*domain.DiscoveredJob, error) {
	return s.repo.Dismiss(id, userID)
}

// Ingest upserts a scrape run and then enforces the retention window. Upserting on
// (user_id, external_id) is what makes a re-run idempotent, so a scraper needs no
// local de-duplication state of its own.
// Ingest stores a batch. receivedAt is when its request arrived: each row it writes
// records it, and a refresh only applies over an older one (see RefreshIfNewer).
func (s *DiscoveredJobService) Ingest(userID string, input *domain.DiscoveredIngestInput, receivedAt time.Time) (*domain.DiscoveredIngestResult, error) {
	now := receivedAt
	if input == nil || len(input.Jobs) == 0 {
		pruned, err := s.repo.PruneOlderThan(userID, s.retentionCutoff())
		if err != nil {
			return nil, err
		}
		return &domain.DiscoveredIngestResult{Pruned: pruned}, nil
	}

	// Companies with a real tracked application, for the applied-before flag. Done
	// here rather than in the scraper: the data already lives next to this code.
	companies, err := s.repo.CompaniesForUser(userID)
	if err != nil {
		return nil, err
	}
	applied := make(map[string]bool, len(companies))
	for _, company := range companies {
		if normalized := normalizeCompany(company); normalized != "" {
			applied[normalized] = true
		}
	}

	externalIDs := make([]string, 0, len(input.Jobs))
	for _, job := range input.Jobs {
		if job.ExternalID != "" {
			externalIDs = append(externalIDs, job.ExternalID)
		}
	}
	existing, err := s.repo.FindByExternalIDs(userID, externalIDs)
	if err != nil {
		return nil, err
	}

	result := &domain.DiscoveredIngestResult{Received: len(input.Jobs)}

	for _, in := range input.Jobs {
		if in.ExternalID == "" || in.JobTitle == "" {
			return nil, appErrors.ErrInvalidInput
		}
		// Whitespace is no description: the scorer reads it as none, so everything
		// that decides on one (a complete refresh, a fit's provenance) must too.
		in.Description = strings.TrimSpace(in.Description)

		applyType := in.ApplyType
		switch applyType {
		case domain.ApplyTypeEasyApply, domain.ApplyTypeExternal, domain.ApplyTypeUnknown:
		default:
			applyType = domain.ApplyTypeUnknown
		}
		appliedBefore := applied[normalizeCompany(in.CompanyName)]

		fit := newFitAssessment(in.Fit, now)
		if fit != nil {
			// An ingest's fit was made from the posting it comes with.
			blind := in.Description == ""
			fit.withoutDescription = &blind
		}

		complete := in.Description != ""
		refresh := func(prev domain.DiscoveredJob) error {
			fields := refreshFields(in, applyType, appliedBefore)
			// An unscored re-scrape keeps the existing assessment.
			if fit != nil {
				fit.addColumns(fields)
			}
			// Without a company, the stored one stays: its flag is worked out again
			// (an application to it may have been added or removed since) for the
			// company the row holds when this refresh writes it.
			var appliedFor func(string) bool
			if in.CompanyName == "" {
				appliedFor = func(company string) bool { return applied[normalizeCompany(company)] }
			}
			// A later complete refresh may already have written this posting; then
			// this older one changes nothing.
			// Updated counts postings already stored, whether or not this request
			// still had anything to write to them (the scrapers report it as
			// "already listed").
			if _, err := s.repo.RefreshIfNewer(prev.ID, now, fields, complete, appliedFor); err != nil {
				return err
			}
			result.Updated++
			return nil
		}

		if prev, ok := existing[in.ExternalID]; ok {
			// A posting retention pruned since the lookup is left gone: it is past the
			// window anyway.
			if err := refresh(prev); err != nil && !errors.Is(err, appErrors.ErrNotFound) {
				return nil, err
			}
			continue
		}

		job := &domain.DiscoveredJob{
			UserID:        userID,
			ExternalID:    in.ExternalID,
			JobTitle:      in.JobTitle,
			CompanyName:   in.CompanyName,
			Location:      in.Location,
			JobURL:        in.JobURL,
			ApplyURL:      in.ApplyURL,
			Source:        in.Source,
			PostedDate:    in.PostedDate,
			ApplyType:     applyType,
			AppliedBefore: appliedBefore,
			Description:   in.Description,
			DiscoveredAt:  now,
		}
		if complete {
			job.RefreshedAt = &now
		}
		if fit != nil {
			fit.applyTo(job)
		}
		created, stored, err := s.repo.CreateIfAbsent(job)
		if err != nil {
			return nil, err
		}
		// A later entry for it in this batch is a refresh of this row.
		existing[in.ExternalID] = *stored
		if !created {
			// A concurrent request stored it first: this one is a refresh of that row.
			// If that row is gone too, nothing holds this posting: fail the request,
			// so the scraper sends it again, rather than report it already listed.
			if err := refresh(*stored); err != nil {
				return nil, fmt.Errorf("store discovered job %s: %w", in.ExternalID, err)
			}
			continue
		}
		result.Created++
	}

	pruned, err := s.repo.PruneOlderThan(userID, s.retentionCutoff())
	if err != nil {
		return nil, err
	}
	result.Pruned = pruned

	return result, nil
}

// refreshFields are the columns a re-scrape of an already stored posting updates.
// DiscoveredAt is never among them, so a posting stays under the day it was first
// seen, and neither is dismissed, so a dismissed row is never resurrected. An empty
// description, posted date, company or location keeps what is stored (a scraper that couldn't read a
// posting's details still sends what it has, and should not erase what an earlier
// run learnt). The apply type is always replaced, unknown included: nothing in a
// refresh shows that how to apply is unchanged, so a stale Easy Apply is worse than
// an honest unknown until the next full read.
func refreshFields(in domain.DiscoveredJobInput, applyType string, appliedBefore bool) map[string]interface{} {
	fields := map[string]interface{}{
		"job_title":  in.JobTitle,
		"job_url":    in.JobURL,
		"apply_url":  in.ApplyURL,
		"source":     in.Source,
		"apply_type": applyType,
	}
	if in.Description != "" {
		fields["description"] = in.Description
	}
	if in.PostedDate != "" {
		fields["posted_date"] = in.PostedDate
	}
	// The company is also what groups a role across boards (match_key), so a blank
	// one would split it off from its other copies.
	// The applied-before flag belongs to the company: a refresh without one keeps the
	// stored company, and with it the flag worked out for that company.
	if in.CompanyName != "" {
		fields["company_name"] = in.CompanyName
		fields["applied_before"] = appliedBefore
	}
	if in.Location != "" {
		fields["location"] = in.Location
	}
	return fields
}
