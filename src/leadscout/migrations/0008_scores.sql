-- Scoring v2: the four sub-scores behind each lead's total (leads.score). One row per business, replaced on each rescore.
create table scores (
    business_id text primary key references businesses(id) on delete cascade,
    fit integer,
    need integer,
    reach integer,
    intent integer,
    total integer,
    reasons_json text,       -- {"need": [...], "fit": [...], "reach": [...], "intent": [...]}; never Google's numbers
    weights_version text,
    scored_at text
);
