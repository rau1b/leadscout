-- Your own call on whether a listing's website is really theirs. Always wins over the automatic check
-- (website_not_theirs) and survives re-audits. Deleted with the business.
create table site_verdicts (
    business_id text primary key references businesses(id) on delete cascade,
    verdict text not null check (verdict in ('theirs', 'not_theirs')),
    decided_at text not null
);
