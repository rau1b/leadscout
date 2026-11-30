-- Findings engine. `audits` stays the one-row-per-business latest summary; audit_runs keeps each audit, and
-- findings holds the problems that run found (a passed check writes nothing).
create table audit_runs (
    id integer primary key,
    business_id text not null references businesses(id) on delete cascade,
    started_at text,
    finished_at text,
    psi_score integer,
    lcp_s real,
    cls real,
    inp_ms integer,
    seo_score integer,
    a11y_score integer,
    best_practices_score integer,
    field_data integer,       -- 1 when LCP/CLS/INP are real-user (field) data, else lab data
    screenshot_path text,     -- relative to the data folder, forward slashes
    error text
);
create index audit_runs_business on audit_runs(business_id);
create table findings (
    id integer primary key,
    audit_run_id integer not null references audit_runs(id) on delete cascade,
    code text not null,
    severity integer not null check (severity between 1 and 3),
    value text,
    evidence_url text,
    evidence_text text        -- at most 200 characters, never an email address or phone number
);
create index findings_run on findings(audit_run_id);
alter table audits add column screenshot_path text;  -- contract C2
alter table audits add column has_title integer;
alter table audits add column has_description integer;
alter table audits add column has_schema integer;      -- LocalBusiness (or a subtype) JSON-LD
alter table audits add column phone_on_page integer;   -- the business's phone (last 10 digits) appears on its pages
alter table audits add column address_on_page integer; -- its locality or pincode appears on its pages
