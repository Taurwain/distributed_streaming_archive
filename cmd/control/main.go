package main

import (
	"context"
	"database/sql"
	"errors"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"archive/internal/cluster"
	"archive/internal/control"
	"archive/internal/demoload"
	_ "github.com/lib/pq"
)

func env(name, fallback string) string {
	if v := os.Getenv(name); v != "" {
		return v
	}
	return fallback
}

func run() error {
	ctx, cancel := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer cancel()
	idle, err := strconv.Atoi(env("IDLE_SECONDS", "180"))
	if err != nil {
		return errors.New("invalid IDLE_SECONDS")
	}
	dsn := os.Getenv("DATABASE_URL")
	if dsn == "" {
		return errors.New("DATABASE_URL is required")
	}
	db, err := sql.Open("postgres", dsn)
	if err != nil {
		return errors.New("cannot open PostgreSQL")
	}
	defer db.Close()
	db.SetMaxOpenConns(10)
	startup, stop := context.WithTimeout(ctx, 60*time.Second)
	defer stop()
	for db.PingContext(startup) != nil {
		select {
		case <-startup.Done():
			return errors.New("PostgreSQL unavailable")
		case <-time.After(time.Second):
		}
	}
	c, err := cluster.New()
	if err != nil {
		return err
	}
	cfg := control.Config{Origin: env("ORIGIN_DIR", "/origin"), Web: env("WEB_DIR", "/web"), Token: os.Getenv("OPERATOR_TOKEN"), Mode: env("MODE", "dynamic"), IdleSeconds: idle}
	s, err := control.New(startup, db, c, cfg)
	if err != nil {
		return err
	}
	stop()
	mux := http.NewServeMux()
	demoload.Register(mux)
	server := &http.Server{Addr: ":8080", Handler: s.Handler(mux), ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 10 * time.Second, WriteTimeout: 30 * time.Second, IdleTimeout: 60 * time.Second}
	done := make(chan error, 1)
	go s.Run(ctx)
	go func() { done <- server.ListenAndServe() }()
	log.Printf("control listening on %s mode=%s", server.Addr, cfg.Mode)
	select {
	case err := <-done:
		return err
	case <-ctx.Done():
		drain, cancel := context.WithTimeout(context.Background(), 20*time.Second)
		defer cancel()
		return server.Shutdown(drain)
	}
}

func main() {
	log.SetFlags(log.LstdFlags | log.LUTC)
	if err := run(); err != nil && !errors.Is(err, http.ErrServerClosed) {
		log.Fatal(err)
	}
}
