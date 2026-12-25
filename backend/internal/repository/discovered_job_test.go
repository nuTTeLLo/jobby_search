package repository

import (
	"os"
	"testing"
	"time"

	"gorm.io/driver/postgres"
	"gorm.io/gorm"

	"job-tracker-backend/internal/domain"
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
	if wrote, err := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "external"}, true); err != nil || !wrote {
		t.Fatalf("first refresh: wrote=%v err=%v", wrote, err)
	}
	// A request that arrived earlier but finished later changes nothing.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{"apply_type": "unknown"}, true); err != nil || wrote {
		t.Fatalf("older refresh: wrote=%v err=%v", wrote, err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.ApplyType != "external" {
		t.Errorf("the newer refresh should stand, got %q", stored.ApplyType)
	}
	// One from the same request (a repeated entry in its batch) still applies.
	if wrote, _ := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "easy_apply"}, true); !wrote {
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
	if wrote, _ := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "unknown"}, false); !wrote {
		t.Fatal("the partial refresh should apply")
	}
	if wrote, _ := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{"description": "full text"}, true); !wrote {
		t.Fatal("the earlier complete refresh should still fill in what the partial one lacked")
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.Description != "full text" {
		t.Errorf("got description %q", stored.Description)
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

func TestSetAppliedBeforeIfCompanyOnlyWhileTheCompanyStays(t *testing.T) {
	db := testDB(t)
	repo := NewDiscoveredJobRepository(db)
	job := &domain.DiscoveredJob{UserID: "u", ExternalID: "seek-applied-test", JobTitle: "Engineer",
		CompanyName: "Acme", AppliedBefore: true, DiscoveredAt: time.Now()}
	if err := db.Create(job).Error; err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { db.Unscoped().Delete(&domain.DiscoveredJob{}, "id = ?", job.ID) })
	var stored domain.DiscoveredJob
	// The application to Acme was removed: the flag is cleared.
	if err := repo.SetAppliedBeforeIfCompany(job.ID, "Acme", false, time.Now()); err != nil {
		t.Fatal(err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.AppliedBefore {
		t.Error("the flag should follow Acme's history")
	}
	// A concurrent refresh moved it to Globex: a flag worked out for Acme isn't stored.
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Update("company_name", "Globex")
	if err := repo.SetAppliedBeforeIfCompany(job.ID, "Acme", true, time.Now()); err != nil {
		t.Fatal(err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.AppliedBefore {
		t.Error("Acme's flag must not land on Globex")
	}
	// Back on Acme, with a complete refresh newer than this request: its flag stands.
	newer := time.Now().UTC()
	db.Model(&domain.DiscoveredJob{}).Where("id = ?", job.ID).Updates(map[string]interface{}{
		"company_name": "Acme", "applied_before": false, "refreshed_at": newer})
	if err := repo.SetAppliedBeforeIfCompany(job.ID, "Acme", true, newer.Add(-time.Minute)); err != nil {
		t.Fatal(err)
	}
	db.First(&stored, "id = ?", job.ID)
	if stored.AppliedBefore {
		t.Error("an older request's flag must not undo a newer complete refresh's")
	}
}
