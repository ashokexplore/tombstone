-- Acme Shop schema. Some of these objects are deliberately obsolete: that is what the demo finds.
CREATE SCHEMA IF NOT EXISTS app;

CREATE TABLE app.customers (
    id          bigserial PRIMARY KEY,
    email       text NOT NULL UNIQUE,
    name        text NOT NULL,
    fax_number  text                      -- nobody has sent a fax since 2009: always NULL
);

CREATE TABLE app.orders (
    id           bigserial PRIMARY KEY,
    customer_id  bigint NOT NULL REFERENCES app.customers(id),
    status       text   NOT NULL,
    legacy_flag  char(1) NOT NULL DEFAULT 'N', -- left over from the 2016 migration: always 'N'
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX idx_orders_customer_id    ON app.orders(customer_id);
CREATE INDEX idx_orders_created_at     ON app.orders(created_at);
CREATE INDEX idx_orders_legacy_status  ON app.orders(status, legacy_flag);   -- old back-office screen, removed

CREATE TABLE app.order_items (
    id        bigserial PRIMARY KEY,
    order_id  bigint NOT NULL REFERENCES app.orders(id),
    sku       text   NOT NULL,
    qty       int    NOT NULL
);
CREATE INDEX idx_order_items_order_id   ON app.order_items(order_id);
CREATE INDEX idx_order_items_legacy_sku ON app.order_items(lower(sku));   -- for a search page that no longer exists

-- 2019 promotion engine, replaced in 2021
CREATE TABLE app.legacy_promo_2019 (id serial PRIMARY KEY, code text NOT NULL, discount numeric(5,2));
CREATE VIEW  app.v_promo_summary AS SELECT code, discount FROM app.legacy_promo_2019;

-- staging table from a one-off import
CREATE TABLE app.tmp_import_batch (id serial, batch int, payload jsonb);

-- notes feature: the UI was removed but the repository class is still in the codebase
CREATE TABLE app.customer_notes_old (id serial PRIMARY KEY, customer_id bigint, note text);

-- written on every order, read only by auditors' offline tools: protected by config
CREATE TABLE app.audit_events (id bigserial PRIMARY KEY, actor text, event text, at timestamptz DEFAULT now());

-- transactional outbox: written by the app, the consumer was decommissioned
CREATE TABLE app.event_outbox (id bigserial PRIMARY KEY, topic text, body jsonb);

CREATE VIEW app.v_customer_dashboard AS
    SELECT c.id, c.name, count(o.id) AS orders
    FROM app.customers c LEFT JOIN app.orders o ON o.customer_id = c.id
    GROUP BY c.id, c.name;

CREATE FUNCTION app.purge_old_outbox() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    DELETE FROM app.event_outbox WHERE id < (SELECT max(id) - 100000 FROM app.event_outbox);
END $$;
