-- The order service's tables.

CREATE TABLE customers (
    id BIGINT PRIMARY KEY,
    email TEXT NOT NULL, -- stored lower-cased
    is_test BOOLEAN NOT NULL DEFAULT FALSE
);

CREATE TABLE orders (
    id BIGINT PRIMARY KEY,
    customer_id BIGINT NOT NULL REFERENCES customers (id),
    total_cents BIGINT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open'
);

CREATE TABLE invoices (
    id BIGINT PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES orders (id),
    amount_cents BIGINT NOT NULL
);

CREATE TABLE ledger_entries (
    id BIGINT PRIMARY KEY,
    account_id BIGINT NOT NULL,
    amount_cents BIGINT NOT NULL,
    currency TEXT NOT NULL
);

CREATE TABLE payment_holds (
    id BIGINT PRIMARY KEY,
    order_id BIGINT NOT NULL REFERENCES orders (id),
    amount_cents BIGINT NOT NULL,
    expires_at TIMESTAMP NOT NULL
);

CREATE TABLE store_credits (
    account_id BIGINT PRIMARY KEY,
    balance_cents BIGINT NOT NULL DEFAULT 0
);

CREATE TABLE tax_rates (
    region TEXT PRIMARY KEY,
    percent INT NOT NULL
);

CREATE TABLE price_floors (
    sku TEXT PRIMARY KEY,
    floor_cents BIGINT NOT NULL CHECK (floor_cents>-1)
);
