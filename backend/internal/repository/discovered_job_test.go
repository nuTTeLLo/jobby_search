package repository

import (
	"errors"
	"os"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"

	"job-tracker-backend/internal/domain"
	appErrors "job-tracker-backend/pkg/errors"
)

// Runs only against a real Postgres: TEST_DATABASE_URL=postgres://... go test ./internal/repository
func testDB(t *testing.T) *gorm.DB {
	dsn := os.Getenv("TEST_DATABASE_URL")
	if dsn == "" {
		t.Skip("TEST_DATABASE_URL not set")
	}
	db, err := gorm.Open(postgres.Open(dsn), &gorm.Config{})
	if err != nil {
		t.Fatal(err)
	}
	if err := db.AutoMigrate(&domain.DiscoveredJob{}); err != nil {
		t.Fatal(err)
	}
	return db
}

func TestRefreshIfNewerSkipsAnOlderRequest(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	newer := time.Now().UTC().Truncate(time.Microsecond)
	older := newer.Add(-time.Minute)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-refresh-test", JobTitle: "Engineer", DiscoveredAt: older}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })

	// A row from before refreshed_at existed: any refresh applies.
	if wrote, err := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "external"}, true, nil); err != nil || !wrote {
		t.Fatalf("first refresh: wrote=%v err=%v", wrote, err)
	}
	// A request that arrived earlier but finished later changes nothing.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{"apply_type": "unknown"}, true, nil); err != nil || wrote {
		t.Fatalf("older refresh: wrote=%v err=%v", wrote, err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.ApplyType != "external" {
		t.Errorf("the newer refresh should stand, got %q", stored.ApplyType)
	}
	// One from the same request (a repeated entry in its batch) still applies.
	if wrote, _ := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "easy_apply"}, true, nil); !wrote {
		t.Error("a refresh from the same request should apply")
	}
	var same domain.DiscoveredJob
	db.First(&same, "id = ?", job.ID)
	if same.ApplyType != "easy_apply" {
		t.Errorf("the same-request refresh should be stored, got %q", same.ApplyType)
	}
}

func TestAPartialRefreshDoesNotBlockAnEarlierCompleteOne(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	newer := time.Now().UTC().Truncate(time.Microsecond)
	older := newer.Add(-time.Minute)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-partial-test", JobTitle: "Engineer", DiscoveredAt: older}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	// A newer card-only refresh lands first, then the older complete one.
	if wrote, _ := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "unknown"}, false, nil); !wrote {
		t.Fatal("the partial refresh should apply")
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.RefreshedAt != nil {
		t.Fatalf("a partial refresh must not set the ordering marker, got %v", stored.RefreshedAt)
	}
	// It applies in full, not as a blank-field fill: its apply type replaces the
	// partial one's, and its arrival time is recorded.
	if wrote, _ := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{
		"description": "full text", "apply_type": "external"}, true, nil); !wrote {
		t.Fatal("the earlier complete refresh should still fill in what the partial one lacked")
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.Description != "full text" || stored.ApplyType != "external" {
		t.Errorf("got description %q, apply type %q", stored.Description, stored.ApplyType)
	}
	if stored.RefreshedAt == nil || !stored.RefreshedAt.Equal(older) {
		t.Errorf("refreshed_at = %v, want %v", stored.RefreshedAt, older)
	}
}

func TestCreateIfAbsentReturnsTheRowAConcurrentRequestStored(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	first := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-conflict-test", JobTitle: "First", DiscoveredAt: time.Now()}
	created, _, err := repo.CreateIfAbsent(first)
	if err != nil || !created {
		t.Fatalf("first insert: created=%v err=%v", created, err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", first.ID) })
	second := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-conflict-test", JobTitle: "Second", DiscoveredAt: time.Now()}
	created, stored, err := repo.CreateIfAbsent(second)
	if err != nil || created || stored == nil || stored.ID != first.ID {
		t.Fatalf("second insert: created=%v stored=%v err=%v", created, stored, err)
	}
}

func TestACompanyLessRefreshFlagsTheCompanyTheRowHolds(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-applied-test", JobTitle: "Engineer",
		CompanyName: "Acme", AppliedBefore: true, DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	appliedTo := map[string]bool{"Globex": true}
	appliedFor := func(company string) bool { return appliedTo[company] }
	card := func() map[string]interface{} { return map[string]interface{}{"job_title": "Engineer"} }
	var stored domain.DiscoveredJob

	// The application to Acme was removed: the flag is cleared.
	if wrote, err := repo.RefreshIfNewer(job.ID, time.Now(), card(), false, appliedFor); err != nil || !wrote {
		t.Fatalf("wrote=%v err=%v", wrote, err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.AppliedBefore {
		t.Error("the flag should follow Acme's history")
	}
	// Another refresh moved it to Globex: the flag is worked out for Globex, not for
	// the company the request first read.
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Update("company_name", "Globex")
	if _, err := repo.RefreshIfNewer(job.ID, time.Now(), card(), false, appliedFor); err != nil {
		t.Fatal(err)
	}
	db.First(&stored, "id = ?", job.ID)
	if !stored.AppliedBefore {
		t.Error("the flag should follow Globex's history")
	}
	// A complete refresh newer than this request has written it: nothing changes.
	newer := time.Now().UTC()
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Updates(map[string]interface{}{
		"applied_before": false, "refreshed_at": newer})
	if wrote, err := repo.RefreshIfNewer(job.ID, newer.Add(-time.Minute), card(), false, appliedFor); err != nil || wrote {
		t.Fatalf("an older request wrote=%v err=%v", wrote, err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.AppliedBefore {
		t.Error("an older request's flag must not undo a newer complete refresh's")
	}
}

func TestAnOlderRefreshOnlyFillsWhatTheNewerOneLacked(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-fill-test", JobTitle: "Engineer",
		DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	older := time.Now().UTC()
	newer := older.Add(time.Second)
	// The newer request, with details but no location, writes first.
	if wrote, err := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{
		"description": "new text", "apply_type": "external"}, true, nil); err != nil || !wrote {
		t.Fatalf("newer: wrote=%v err=%v", wrote, err)
	}
	// The older one fills in the location, and changes nothing the newer one wrote.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{
		"description": "old text", "apply_type": "easy_apply", "location": "Melbourne VIC",
		"company_name": "Acme", "applied_before": true}, true, nil); err != nil || !wrote {
		t.Fatalf("older: wrote=%v err=%v", wrote, err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.Description != "new text" || stored.ApplyType != "external" {
		t.Errorf("the newer refresh was overwritten: %q %q", stored.Description, stored.ApplyType)
	}
	if stored.Location != "Melbourne VIC" || stored.CompanyName != "Acme" || !stored.AppliedBefore {
		t.Errorf("blank columns not filled: %q %q %v", stored.Location, stored.CompanyName, stored.AppliedBefore)
	}
	if stored.RefreshedAt == nil || stored.RefreshedAt.Before(newer.Add(-time.Millisecond)) {
		t.Errorf("refreshed_at moved back: %v", stored.RefreshedAt)
	}
	// Nothing left to fill: the older request changes nothing.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{
		"location": "Sydney NSW"}, false, nil); err != nil || wrote {
		t.Fatalf("again: wrote=%v err=%v", wrote, err)
	}
}

func TestAnOlderRefreshFillsAFitOnlyWhereThereIsNone(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-fit-fill-test", JobTitle: "Engineer",
		DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	older := time.Now().UTC()
	newer := older.Add(time.Second)
	scored := func(score int) map[string]interface{} {
		return map[string]interface{}{"description": "text", "fit_score": score, "fit_summary": "summary",
			"fit_strengths": domain.StringList{}, "fit_gaps": domain.StringList{}, "fit_flags": domain.StringList{},
			"fit_model": "m", "fit_scored_at": older}
	}
	// The newer request, unscored, writes first; the older scored one fills the fit in.
	if _, err := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"description": "text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	if wrote, err := repo.RefreshIfNewer(job.ID, older, scored(4), true, nil); err != nil || !wrote {
		t.Fatalf("wrote=%v err=%v", wrote, err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.FitScore == nil || *stored.FitScore != 4 || stored.FitSummary != "summary" {
		t.Fatalf("fit not filled: %v %q", stored.FitScore, stored.FitSummary)
	}
	// A posting already scored keeps its assessment.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, scored(2), true, nil); err != nil || wrote {
		t.Fatalf("over a fit: wrote=%v err=%v", wrote, err)
	}
	db.First(&stored, "id = ?", job.ID)
	if *stored.FitScore != 4 {
		t.Errorf("an existing fit was replaced: %d", *stored.FitScore)
	}
	// The posting was revised after the older request read it: its fit assessed text
	// that is no longer stored, so the revised posting stays unscored.
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Updates(map[string]interface{}{
		"description": "revised text", "fit_score": nil})
	if wrote, err := repo.RefreshIfNewer(job.ID, older, scored(3), true, nil); err != nil || wrote {
		t.Fatalf("over revised details: wrote=%v err=%v", wrote, err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.FitScore != nil {
		t.Errorf("a fit of the old text landed on the revised posting: %d", *stored.FitScore)
	}
}

func TestRefreshingAPostingNoLongerStoredIsNotFound(t *testing.T) {
	repo := NewDiscoveredJobRepository(testDB(t))
	wrote, err := repo.RefreshIfNewer("00000000-0000-0000-0000-000000000000", time.Now(),
		map[string]interface{}{"job_title": "Engineer"}, false, nil)
	if wrote || !errors.Is(err, appErrors.ErrNotFound) {
		t.Fatalf("wrote=%v err=%v, want ErrNotFound", wrote, err)
	}
}

func TestAFitScoredWithoutADescriptionIsClearedWhenOneArrives(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	scored := time.Now().UTC()
	two, four := 2, 4
	newJob := func(externalID, description string) *domain.DiscoveredJob {
		job := &domain.DiscoveredJob{UserID: "u", ExternalID: externalID, JobTitle: "Engineer",
			Description: description, FitScore: &two, FitSummary: "from the title alone",
			FitScoredAt: &scored, DiscoveredAt: time.Now()}
		if err := db.Create(job).Error; err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
		return job
	}
	stored := func(job *domain.DiscoveredJob) domain.DiscoveredJob {
		var row domain.DiscoveredJob
		db.First(&row, "id = ?", job.ID)
		return row
	}

	// Scored blind, then the description arrives: the fit is cleared for the sweep.
	blind := newJob("seek-blind-test", "")
	if _, err := repo.RefreshIfNewer(blind.ID, time.Now(), map[string]interface{}{"description": "full text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(blind); row.FitScore != nil || row.FitSummary != "" || row.FitScoredAt != nil {
		t.Errorf("blind fit kept: %v %q %v", row.FitScore, row.FitSummary, row.FitScoredAt)
	}

	// A fit made from a description stays when the description is refreshed.
	read := newJob("seek-read-test", "old text")
	if _, err := repo.RefreshIfNewer(read.ID, time.Now(), map[string]interface{}{"description": "new text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(read); row.FitScore == nil || *row.FitScore != 2 {
		t.Errorf("a fit made from a description was cleared: %v", row.FitScore)
	}

	// A refresh that brings the description and its own fit stores that fit.
	rescored := newJob("seek-rescored-test", "")
	if _, err := repo.RefreshIfNewer(rescored.ID, time.Now(), map[string]interface{}{
		"description": "full text", "fit_score": four, "fit_summary": "read", "fit_scored_at": scored}, true, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(rescored); row.FitScore == nil || *row.FitScore != 4 {
		t.Errorf("the refresh's own fit was not stored: %v", row.FitScore)
	}

	// A copy with no description of its own, carrying a fit scored from another copy's
	// text, keeps that fit when its own description arrives.
	fromSibling := newJob("seek-sibling-test", "")
	no := false
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", fromSibling.ID).Update("fit_without_description", &no)
	if _, err := repo.RefreshIfNewer(fromSibling.ID, time.Now(), map[string]interface{}{"description": "full text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(fromSibling); row.FitScore == nil {
		t.Error("a fit scored from another copy's text was cleared")
	}

	// One recorded as blind is cleared, as a fit from before the record is above.
	recorded := newJob("seek-recorded-blind-test", "")
	yes := true
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", recorded.ID).Update("fit_without_description", &yes)
	if _, err := repo.RefreshIfNewer(recorded.ID, time.Now(), map[string]interface{}{"description": "full text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(recorded); row.FitScore != nil || row.FitWithoutDescription != nil {
		t.Errorf("recorded blind fit kept: %v %v", row.FitScore, row.FitWithoutDescription)
	}

	// A card-only refresh, still without a description, leaves the blind fit alone.
	card := newJob("seek-card-test", "")
	if _, err := repo.RefreshIfNewer(card.ID, time.Now(), map[string]interface{}{"job_title": "Engineer"}, false, nil); err != nil {
		t.Fatal(err)
	}
	if row := stored(card); row.FitScore == nil {
		t.Error("a card-only refresh cleared the fit")
	}
}

func TestAFitScoredWithoutADescriptionIsStoredOnlyWhileThereIsNone(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-fit-blind-test", JobTitle: "Engineer", DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	if err := repo.SetFitWithoutDescription(job.ID, "u", map[string]interface{}{"fit_score": 2, "fit_without_description": true}); err != nil {
		t.Fatalf("still without a description: %v", err)
	}
	// The description arrives (clearing the fit), then a late blind write is refused.
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Updates(map[string]interface{}{
		"description": "full text", "fit_score": nil})
	if err := repo.SetFitWithoutDescription(job.ID, "u", map[string]interface{}{"fit_score": 3}); !errors.Is(err, appErrors.ErrConflict) {
		t.Fatalf("got %v, want ErrConflict", err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.FitScore != nil {
		t.Errorf("a blind fit landed beside a description: %v", *stored.FitScore)
	}
	if err := repo.SetFitWithoutDescription("00000000-0000-0000-0000-000000000000", "u",
		map[string]interface{}{"fit_score": 2}); !errors.Is(err, appErrors.ErrNotFound) {
		t.Fatalf("missing posting: got %v, want ErrNotFound", err)
	}
	if err := repo.SetFitWithoutDescription(job.ID, "someone-else", map[string]interface{}{"fit_score": 2}); !errors.Is(err, appErrors.ErrNotFound) {
		t.Fatalf("another user's posting: got %v, want ErrNotFound", err)
	}
}

func TestAWhitespaceDescriptionCountsAsNone(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	two := 2
	scored := time.Now().UTC()
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-whitespace-test", JobTitle: "Engineer",
		Description: " \n\t\u00a0", DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	// A fit scored without a description is stored beside whitespace.
	if err := repo.SetFitWithoutDescription(job.ID, "u", map[string]interface{}{
		"fit_score": two, "fit_scored_at": scored}); err != nil {
		t.Fatalf("beside whitespace: %v", err)
	}
	// And cleared, as blind, when real text arrives.
	if _, err := repo.RefreshIfNewer(job.ID, time.Now(), map[string]interface{}{"description": "full text"}, true, nil); err != nil {
		t.Fatal(err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.FitScore != nil || stored.Description != "full text" {
		t.Errorf("fit %v, description %q", stored.FitScore, stored.Description)
	}
}
