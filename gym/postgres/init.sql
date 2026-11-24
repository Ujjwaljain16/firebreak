-- Gym database (system under test). Firebreak's own Postgres is separate (decisions.md D-009).
CREATE TABLE payments (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    order_id     text        NOT NULL,
    amount_cents integer     NOT NULL CHECK (amount_cents > 0),
    currency     char(3)     NOT NULL,
    created_at   timestamptz NOT NULL DEFAULT now()
);
