// Package migrations applies the embedded, ordered catalog migrations.
package migrations

import (
	"context"
	"database/sql"
	"embed"
	"fmt"
)

//go:embed *.sql
var files embed.FS

func Apply(ctx context.Context, db *sql.DB) error {
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer tx.Rollback()
	if _, err = tx.ExecContext(ctx, `
 SELECT pg_advisory_xact_lock(610981);
 CREATE TABLE IF NOT EXISTS archive_migrations (
 name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now()
 )`); err != nil {
		return err
	}
	entries, err := files.ReadDir(".")
	if err != nil {
		return err
	}
	for _, entry := range entries {
		name := entry.Name()
		var done bool
		if err = tx.QueryRowContext(ctx, "SELECT EXISTS(SELECT FROM archive_migrations WHERE name=$1)", name).Scan(&done); err != nil {
			return err
		}
		if done {
			continue
		}
		script, err := files.ReadFile(name)
		if err != nil {
			return err
		}
		if _, err = tx.ExecContext(ctx, string(script)); err != nil {
			return fmt.Errorf("%s: %w", name, err)
		}
		if _, err = tx.ExecContext(ctx, "INSERT INTO archive_migrations(name) VALUES ($1)", name); err != nil {
			return err
		}
	}
	return tx.Commit()
}
