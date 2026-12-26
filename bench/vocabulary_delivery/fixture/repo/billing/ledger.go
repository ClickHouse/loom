// Package billing posts money movements to the ledger.
package billing

import "errors"

// LedgerEntry is one posted movement of money, in cents.
type LedgerEntry struct {
	ID          int64
	AccountID   int64
	AmountCents int64
	Currency    string
}

// Refund is money paid back to a customer.
type Refund struct {
	ID          int64
	RefundCents int64
	Reason      string
}

// Merchant is a seller paid by the settlement runs.
type Merchant struct {
	ID       int64
	Name     string
	Currency string
}

// Settler closes the batches of a settlement run.
type Settler interface {
	Close(batchID int64) error
	Retry(batchID int64) error
}

// Reconciler matches ledger entries against bank lines.
type Reconciler interface {
	Match(entry LedgerEntry) bool
	Report() string
}

// Dispatcher sends the payouts of a subscription term.
type Dispatcher struct {
	PausedAt int64
	// RenewsAt is the first day of the next term.
	RenewsAt int64
	Currency string
}

// Reverse returns the entry that cancels this one.
func (e LedgerEntry) Reverse() LedgerEntry {
	return LedgerEntry{ID: -e.ID, AccountID: e.AccountID, AmountCents: -e.AmountCents, Currency: e.Currency}
}

// PostEntry writes one entry to the ledger.
func PostEntry(entry LedgerEntry) error {
	if entry.AmountCents == 0 {
		return errors.New("empty entry")
	}
	return nil
}

// SettleBatch closes a batch of entries and returns its total.
func SettleBatch(batch []LedgerEntry) (int64, error) {
	var total int64
	for _, e := range batch {
		total += e.AmountCents
	}
	return total, nil
}

// HoldPayment keeps a card authorization until the parcel ships.
func HoldPayment(accountID int64, amountCents int64) error {
	if amountCents <= 0 {
		return errors.New("nothing to hold")
	}
	return nil
}
