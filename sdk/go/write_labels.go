package loom

import (
	"context"
	"sync"
	"time"
)

// WriteLabelsPendingFor is how long a client built with Config.RequireWriteLabels keeps a
// "pending" answer before it reads ops.capabilities again.
const WriteLabelsPendingFor = 30 * time.Second

const (
	writeLabelsEnforced    = "enforced"
	writeLabelsPendingText = "this server stores writes unlabelled until every replica runs the label release"
)

// writeLabelsReading is the server's write_labels as a client last read it.
type writeLabelsReading struct {
	mu    sync.Mutex
	value string
	until time.Time
}

// requireLabelledWrites returns the CodeNotApplied Error for op unless the server reports
// write_labels "enforced", read from ops.capabilities once the kept answer lapsed. A
// server that answers no such key, or another value, reads as "pending".
func (c *clientTransport) requireLabelledWrites(ctx context.Context, op string) error {
	held := c.writeLabels
	held.mu.Lock()
	value, kept := held.value, held.value == writeLabelsEnforced || c.now().Before(held.until)
	held.mu.Unlock()
	if !kept {
		var caps struct {
			WriteLabels string `json:"write_labels"`
		}
		if err := c.call(capabilitiesReadContext(ctx), "ops.capabilities", struct{}{}, &caps); err != nil {
			return err
		}
		value = "pending"
		if caps.WriteLabels == writeLabelsEnforced {
			value = writeLabelsEnforced
		}
		held.mu.Lock()
		held.value, held.until = value, c.now().Add(WriteLabelsPendingFor)
		held.mu.Unlock()
	}
	if value == writeLabelsEnforced {
		return nil
	}
	return &Error{
		Op: op, Code: CodeNotApplied, Message: op + ": " + writeLabelsPendingText,
		Category: CategoryDependency, Retryable: true,
		notApplied: &notAppliedDetail{fields: []string{"write_labels"}},
	}
}

// capabilitiesReadContext is ctx without the per-call options of the write it guards:
// the read sends no caller idempotency key or request id, and fills no response capture.
func capabilitiesReadContext(ctx context.Context) context.Context {
	ctx = context.WithValue(ctx, idempotencyKeyContextKey{}, nil)
	ctx = context.WithValue(ctx, requestIDContextKey{}, nil)
	return context.WithValue(ctx, responseMetadataContextKey{}, (*ResponseMetadataCapture)(nil))
}
