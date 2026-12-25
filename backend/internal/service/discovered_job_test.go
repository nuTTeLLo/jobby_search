package service

import (
	"testing"
	"time"

	"job-tracker-backend/internal/domain"
	"job-tracker-backend/internal/repository"
)

func TestMatchKey(t *testing.T) {
	key := func(company, title string) string {
		return matchKey(&domain.DiscoveredJob{ID: company + title, CompanyName: company, JobTitle: title})
	}

	same := []struct{ a, b [2]string }{
		{[2]string{"Acme Pty Ltd", "Senior Full-Stack Engineer"}, [2]string{"acme", "Senior Full Stack Engineer"}},
		{[2]string{"Motorola Solutions", "Senior Fullstack Softare Engineer (Web)"}, [2]string{"Motorola Solutions", "Senior Fullstack Softare Engineer (Web)"}},
		{[2]string{"REA Group", "Software Engineer"}, [2]string{"REA", "software engineer"}},
		// Seen in a real run: LinkedIn and Indeed name the bank differently.
		{[2]string{"Commonwealth Bank", "Staff Software Engineer (AWS and AI)"}, [2]string{"Commonwealth Bank of Australia", "Staff Software Engineer (AWS and AI)"}},
		// Seek and LinkedIn: a brand alias on one side, a region suffix on the other.
		{[2]string{"Allume Energy", "Data Engineer"}, [2]string{"Allume ANZ", "Data Engineer"}},
		{[2]string{"Acme NZ", "Data Engineer"}, [2]string{"Acme", "Data Engineer"}},
		{[2]string{"Rauland Australia and New Zealand", "Data Engineer"}, [2]string{"Rauland", "Data Engineer"}},
	}
	for _, tc := range same {
		if ka, kb := key(tc.a[0], tc.a[1]), key(tc.b[0], tc.b[1]); ka != kb {
			t.Errorf("%v and %v should match: %q != %q", tc.a, tc.b, ka, kb)
		}
	}

	different := []struct{ a, b [2]string }{
		{[2]string{"REA Group", "Software Engineer"}, [2]string{"REA Group", "Software Engineer - Mobile"}},
		{[2]string{"Acme", "Data Engineer"}, [2]string{"Globex", "Data Engineer"}},
		// No company to match on: each posting stands alone.
		{[2]string{"", "Data Engineer"}, [2]string{"", "Data Engineer "}},
	}
	for _, tc := range different {
		if ka, kb := key(tc.a[0], tc.a[1]), key(tc.b[0], tc.b[1]); ka == kb {
			t.Errorf("%v and %v should not match, both %q", tc.a, tc.b, ka)
		}
	}
}

func TestNewFitAssessment(t *testing.T) {
	scoredAt := time.Now()

	for _, score := range []int{0, 6, -1} {
		if fit := newFitAssessment(&domain.Fit{Score: score}, scoredAt); fit != nil {
			t.Errorf("score %d should be dropped, got %+v", score, fit)
		}
	}
	if fit := newFitAssessment(nil, scoredAt); fit != nil {
		t.Errorf("nil input should give no assessment, got %+v", fit)
	}

	fit := newFitAssessment(&domain.Fit{
		Score:     4,
		Summary:   "  Good stack match.  ",
		Strengths: []string{"Go", " ", "Postgres "},
		Flags:     nil,
		Model:     "claude-haiku-5-5",
	}, scoredAt)
	if fit == nil {
		t.Fatal("score 4 should be kept")
	}

	var job domain.DiscoveredJob
	fit.applyTo(&job)
	if job.FitScore == nil || *job.FitScore != 4 || job.FitSummary != "Good stack match." {
		t.Errorf("unexpected applied fit: score=%v summary=%q", job.FitScore, job.FitSummary)
	}
	if len(job.FitStrengths) != 2 || job.FitStrengths[1] != "Postgres" {
		t.Errorf("strengths should be trimmed with blanks dropped, got %q", job.FitStrengths)
	}
	if job.FitFlags == nil || len(job.FitFlags) != 0 {
		t.Errorf("missing flags should be an empty list, got %#v", job.FitFlags)
	}

	fields := map[string]interface{}{}
	fit.addColumns(fields)
	if fields["fit_score"] != 4 || fields["fit_scored_at"] != scoredAt {
		t.Errorf("unexpected update columns: %v", fields)
	}
}

func TestLatestApplications(t *testing.T) {
	day := func(d int) time.Time { return time.Date(2026, 10, d, 0, 0, 0, 0, time.UTC) }
	rejected := day(20)

	latest := latestApplications([]repository.AppliedJob{
		// Latest application rejected: the rejection shows.
		{CompanyName: "Acme Pty Ltd", AppliedAt: day(1)},
		{CompanyName: "Acme", AppliedAt: day(10), RejectedAt: &rejected},
		// Rejected, then applied again: the live application wins.
		{CompanyName: "Globex", AppliedAt: day(10)},
		{CompanyName: "Globex", AppliedAt: day(1), RejectedAt: &rejected},
		// No usable company name.
		{CompanyName: "!!!", AppliedAt: day(1)},
	})

	if len(latest) != 2 {
		t.Fatalf("got %d companies, want 2: %v", len(latest), latest)
	}
	if got := latest["acme"]; !got.AppliedAt.Equal(day(10)) || got.RejectedAt == nil {
		t.Errorf("acme = %+v, want the rejected application from day 10", got)
	}
	if got := latest["globex"]; !got.AppliedAt.Equal(day(10)) || got.RejectedAt != nil {
		t.Errorf("globex = %+v, want the live application from day 10", got)
	}
}

func TestRefreshFieldsKeepsWhatAScrapeCouldNotFind(t *testing.T) {
	full := refreshFields(domain.DiscoveredJobInput{
		JobTitle: "Engineer", PostedDate: "2026-12-21", Description: "text", CompanyName: "Acme", Location: "Melbourne",
	}, domain.ApplyTypeExternal, false)
	for _, column := range []string{"posted_date", "description", "company_name", "location"} {
		if _, ok := full[column]; !ok {
			t.Errorf("a full re-scrape should update %s", column)
		}
	}

	partial := refreshFields(domain.DiscoveredJobInput{JobTitle: "Engineer"}, domain.ApplyTypeUnknown, false)
	for _, column := range []string{"posted_date", "description", "company_name", "location"} {
		if _, ok := partial[column]; ok {
			t.Errorf("an empty %s should keep the stored value", column)
		}
	}
	if partial["apply_type"] != domain.ApplyTypeUnknown {
		t.Errorf("an unknown apply type should still be stored, got %v", partial["apply_type"])
	}
}

func TestRefreshedAppliedBeforeFollowsTheCompanyThatStays(t *testing.T) {
	applied := map[string]bool{normalizeCompany("Acme"): true}
	prev := domain.DiscoveredJob{CompanyName: "Acme"}
	if !refreshedAppliedBefore(applied, domain.DiscoveredJobInput{}, prev) {
		t.Error("an empty company keeps Acme, so the flag should stay true")
	}
	if refreshedAppliedBefore(applied, domain.DiscoveredJobInput{CompanyName: "Globex"}, prev) {
		t.Error("a new company should be checked as sent")
	}
}

func TestARepeatedPostingInOneBatchSeesTheCompanyJustStored(t *testing.T) {
	applied := map[string]bool{normalizeCompany("Acme"): true}
	prev := domain.DiscoveredJob{CompanyName: "Acme"}
	// First entry moves the posting to Globex; the second sends no company.
	first := domain.DiscoveredJobInput{CompanyName: "Globex"}
	if refreshedAppliedBefore(applied, first, prev) {
		t.Fatal("Globex has no application")
	}
	prev = afterRefresh(prev, first)
	if refreshedAppliedBefore(applied, domain.DiscoveredJobInput{}, prev) {
		t.Error("the second entry keeps Globex, so the flag should stay false, not follow the old Acme")
	}
	if afterRefresh(prev, domain.DiscoveredJobInput{}).CompanyName != "Globex" {
		t.Error("an empty company should keep the one stored")
	}
}
