package billing

// Payout is money sent to a merchant in one settlement run.
type Payout struct {
	ID          int64
	AmountCents int64
	Merchant    string
}
