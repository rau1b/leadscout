-- Show & close (Phase 4 Step 3): packages, one deal per business, and proposal accepts from the preview host.

-- What you sell. Never deleted (deals point at them); switch one off with active = 0.
create table packages (
    id integer primary key,
    name text not null,
    price_inr integer not null check (price_inr > 0),
    inclusions_json text not null default '[]',
    active integer not null default 1,
    created_at text not null
);

-- One deal per business, like demos. Cascades with the business, so forget() removes it.
-- status: 'open' (no proposal online yet), 'sent' (proposal online at <base_url>/p/<proposal_slug>/), 'accepted'.
-- Won and lost stay on leads.status (contract C6); won_at here mirrors the day it was won, for the revenue report.
-- paid_inr, note and won_at go beyond the plan's column list: they hold what the old leads columns held.
create table deals (
    id integer primary key,
    business_id text not null unique references businesses(id) on delete cascade,
    package_id integer references packages(id),
    quote_inr integer,
    timeline text,
    proposal_slug text unique,
    sent_at text,
    expires_at text,
    accepted_at text,
    status text not null default 'open' check (status in ('open', 'sent', 'accepted')),
    paid_inr integer,
    note text,
    won_at text,
    created_at text not null
);

-- One-time copy of today's deal columns on leads. The old columns stay in place, unused.
insert into deals (business_id, quote_inr, paid_inr, note, won_at, created_at)
select business_id, quote_inr, paid_inr, deal_note, won_at, coalesce(updated_at, '')
from leads
where quote_inr is not null or paid_inr is not null or deal_note is not null or won_at is not null;

-- preview_items learns a third kind, 'accept' (value = proposal slug). SQLite can't change a check constraint,
-- so the table is rebuilt with the same rows.
create table preview_items_new (
    key text primary key,
    kind text not null check (kind in ('view', 'unsub', 'accept')),
    value text not null,
    at text not null,
    received_at text not null,
    done_at text,
    note text
);
insert into preview_items_new (key, kind, value, at, received_at, done_at, note)
select key, kind, value, at, received_at, done_at, note from preview_items;
drop table preview_items;
alter table preview_items_new rename to preview_items;
create index if not exists idx_preview_items_pending on preview_items(done_at, kind);
