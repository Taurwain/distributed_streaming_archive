package control

import (
	"context"
	"errors"
	"log"
	"sync"
	"time"
)

const (
	cold    = "COLD"
	warming = "WARMING"
	hot     = "HOT"
	cooling = "COOLING"
	failed  = "ERROR"
)

type operation struct {
	State      string    `json:"state"`
	Mode       string    `json:"mode"`
	Generation int64     `json:"generation"`
	Changed    time.Time `json:"changed_at"`
	Activity   time.Time `json:"last_activity"`
	Lease      time.Time `json:"lease_until"`
	Deadline   time.Time `json:"deadline"`
	Attempts   int       `json:"attempts"`
	NextTry    time.Time `json:"next_attempt"`
	Ensured    bool      `json:"ensured"`
	Deleting   bool      `json:"deleting"`
	Rewarm     bool      `json:"rewarm"`
	Reason     string    `json:"reason"`
	Error      string    `json:"error_code"`
}

func seconds(n int) time.Duration { return time.Duration(n) * time.Second }

var errActiveLimit = errors.New("active video limit reached")

func (op operation) needsSlot() bool {
	return op.Deleting || op.State == warming || op.State == hot || op.State == cooling
}

func (s *Server) reserveSlot() bool {
	select {
	case s.slots <- struct{}{}:
		return true
	default:
		return false
	}
}

func (s *Server) warm(op operation, now time.Time) operation {
	return operation{State: warming, Generation: op.Generation + 1, Mode: s.cfg.Mode, Activity: now, Deadline: now.Add(seconds(s.policy.Timeout))}
}

func (s *Server) demand(ctx context.Context, v *video, retry bool) error {
	now := time.Now().UTC()
	op := v.op
	if retry && op.State != failed && op.State != cold {
		return errConflict
	}
	switch op.State {
	case cold:
		op = s.warm(op, now)
	case failed:
		if !retry {
			return errUnavailable
		}
		if op.Deleting {
			op.State = cooling
			op.Rewarm = true
			op.Error = ""
			op.NextTry = time.Time{}
		} else {
			op = s.warm(op, now)
		}
	case cooling:
		if op.Deleting {
			op.Rewarm = true
		} else {
			op.State = hot
			op.Reason = ""
		}
	}
	op.Activity = now
	if op.State == hot {
		op.Lease = now.Add(seconds(s.policy.Lease))
	}
	return s.save(ctx, v, op)
}

var errUnavailable = errors.New("operator retry required")

// One worker per ID. Cluster calls run outside v.mu so a prepare can always
// mark demand during a slow Delete, including between Delete and Status.
func (s *Server) Run(ctx context.Context) {
	ticker := time.NewTicker(time.Second)
	defer ticker.Stop()
	var wg sync.WaitGroup
	defer wg.Wait()
	workers := map[string]bool{}
	for {
		for _, v := range s.videos() {
			if workers[v.reg.ID] {
				continue
			}
			workers[v.reg.ID] = true
			wg.Add(1)
			go func() {
				defer wg.Done()
				tick := time.NewTicker(time.Second)
				defer tick.Stop()
				for {
					if err := s.reconcile(ctx, v); err != nil && ctx.Err() == nil {
						log.Printf("video_id=%s reconcile: %v", v.reg.ID, err)
					}
					select {
					case <-ctx.Done():
						return
					case <-tick.C:
					}
				}
			}()
		}
		select {
		case <-ctx.Done():
			return
		case <-ticker.C:
		}
	}
}

func (s *Server) reconcile(ctx context.Context, v *video) error {
	v.mu.Lock()
	defer v.mu.Unlock()
	now := time.Now().UTC()
	op := v.op
	if op.State == cold || op.State == failed && !op.Deleting {
		return nil
	}
	if op.Mode != s.cfg.Mode && (op.State == hot || op.State == warming || op.State == cooling) {
		op.Mode = s.cfg.Mode
		op.Rewarm = op.State != cooling || op.Rewarm
		op.State = cooling
		op.Deleting = true
		op.NextTry = time.Time{}
		return s.save(ctx, v, op)
	}
	if op.State == cooling || op.Deleting {
		if !op.Deleting {
			op.Deleting = true
			if err := s.save(ctx, v, op); err != nil {
				return err
			}
		}
		if now.Before(op.NextTry) {
			return nil
		}
		return s.remove(ctx, v)
	}
	if op.State == warming {
		if !now.Before(op.Deadline) {
			return s.fail(ctx, v, "WARM_TIMEOUT", "no Ready replica before deadline")
		}
		if now.Before(op.NextTry) {
			return nil
		}
		if !op.Ensured {
			v.mu.Unlock()
			err := v.reg.verify(s.cfg.Origin)
			if err == nil {
				call, cancel := context.WithTimeout(ctx, 10*time.Second)
				err = s.cluster.Ensure(call, v.reg.ID, s.cfg.Mode)
				cancel()
			}
			v.mu.Lock()
			if ctx.Err() != nil {
				return ctx.Err()
			}
			if err != nil {
				return s.retryLater(ctx, v, err)
			}
			op = v.op
			op.Attempts++
			op.Ensured = true
			op.Reason = ""
			if err = s.save(ctx, v, op); err != nil {
				return err
			}
		}
	}
	call, cancel := context.WithTimeout(ctx, 5*time.Second)
	v.mu.Unlock()
	desired, ready, err := s.cluster.Status(call, v.reg.ID)
	cancel()
	v.mu.Lock()
	now = time.Now().UTC()
	op = v.op
	if err != nil {
		v.warning = err.Error()
		// Unknown readiness is never an idle measurement.
		return err
	}
	if ready > 0 && (op.State == warming || v.observed.IsZero()) {
		// A Ready pod can precede DNS and EndpointSlice propagation. Never
		// publish HOT until an actual GET through the Service has succeeded.
		v.mu.Unlock()
		probe, stop := context.WithTimeout(ctx, 2*time.Second)
		_, routeErr := s.fetch(probe, v, v.files[manifest])
		stop()
		v.mu.Lock()
		now = time.Now().UTC()
		op = v.op
		if routeErr != nil {
			v.desired, v.ready = desired, ready
			if op.State == hot {
				op = s.warm(op, now)
			}
			op.Reason = routeErr.Error()
			return s.save(ctx, v, op)
		}
	}
	v.desired, v.ready, v.observed, v.warning = desired, ready, now, ""
	if op.State == warming {
		if ready > 0 {
			// Dynamic Ensure defers HPA creation until the first Ready replica.
			if s.cfg.Mode == "dynamic" {
				v.mu.Unlock()
				call, cancel := context.WithTimeout(ctx, 10*time.Second)
				err := s.cluster.Ensure(call, v.reg.ID, s.cfg.Mode)
				cancel()
				v.mu.Lock()
				if ctx.Err() != nil {
					return ctx.Err()
				}
				if err != nil {
					return s.retryLater(ctx, v, err)
				}
				op = v.op
				now = time.Now().UTC()
			}
			if !now.Before(op.Deadline) {
				return s.fail(ctx, v, "WARM_TIMEOUT", "delivery route missed warming deadline")
			}
			op.State = hot
			op.Activity = now
			op.Lease = now.Add(seconds(s.policy.Lease))
			op.Deadline = time.Time{}
			op.NextTry = time.Time{}
			op.Reason = ""
		} else if desired == 0 {
			return s.retryLater(ctx, v, errors.New("deployment missing"))
		}
	} else if ready == 0 {
		op = s.warm(op, now)
		op.Reason = "lost all Ready replicas"
	} else {
		if v.traffic.last.After(op.Activity) {
			op.Activity = v.traffic.last
		}
		if now.Sub(op.Activity) >= seconds(s.policy.Idle) && now.After(op.Lease) && v.traffic.active == 0 && s.metricsFresh(now) {
			op.State = cooling
			op.Generation++
			op.Reason = "idle"
		}
	}
	return s.save(ctx, v, op)
}

func (s *Server) retryLater(ctx context.Context, v *video, cause error) error {
	op := v.op
	if !op.Ensured {
		op.Attempts++
	}
	op.Ensured = false
	op.Reason = cause.Error()
	if op.Attempts >= s.policy.Attempts {
		op.State = failed
		op.Error = "WARM_FAILED"
		op.Deleting = true
	} else {
		op.NextTry = time.Now().UTC().Add(seconds(5 * op.Attempts))
	}
	return s.save(ctx, v, op)
}

func (s *Server) fail(ctx context.Context, v *video, code, reason string) error {
	op := v.op
	op.State, op.Error, op.Reason, op.Deleting = failed, code, reason, true
	op.NextTry = time.Time{}
	return s.save(ctx, v, op)
}

func (s *Server) remove(ctx context.Context, v *video) error {
	call, cancel := context.WithTimeout(ctx, 10*time.Second)
	defer cancel()
	v.mu.Unlock()
	err := s.cluster.Delete(call, v.reg.ID)
	var desired, ready int
	if err == nil {
		desired, ready, err = s.cluster.Status(call, v.reg.ID)
	}
	v.mu.Lock()
	op := v.op
	if err != nil {
		v.warning = err.Error()
		op.NextTry = time.Now().UTC().Add(5 * time.Second)
		return s.save(ctx, v, op)
	}
	v.desired, v.ready, v.observed, v.warning = desired, ready, time.Now().UTC(), ""
	if desired != 0 || ready != 0 {
		return nil
	}
	op.Deleting = false
	op.Ensured = false
	op.NextTry = time.Time{}
	if op.Rewarm {
		op = s.warm(op, time.Now().UTC())
	} else if op.State != failed {
		op = operation{State: cold, Generation: op.Generation, Mode: s.cfg.Mode}
	}
	return s.save(ctx, v, op)
}
