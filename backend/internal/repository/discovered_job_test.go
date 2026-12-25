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
	if wrote, err := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "external"}); err != nil || !wrote {
		t.Fatalf("first refresh: wrote=%v err=%v", wrote, err)
	}
	// A request that arrived earlier but finished later changes nothing.
	if wrote, err := repo.RefreshIfNewer(job.ID, older, map[string]interface{}{"apply_type": "unknown"}); err != nil || wrote {
		t.Fatalf("older refresh: wrote=%v err=%v", wrote, err)
	}
	var stored domain.DiscoveredJob
	db.First(&stored, "id = ?", job.ID)
	if stored.ApplyType != "external" {
		t.Errorf("the newer refresh should stand, got %q", stored.ApplyType)
	}
	// One from the same request (a repeated entry in its batch) still applies.
	if wrote, _ := repo.RefreshIfNewer(job.ID, newer, map[string]interface{}{"apply_type": "easy_apply"}); !wrote {
		t.Error("a refresh from the same request should apply")
	}
}
