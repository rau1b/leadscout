-- Visit planner: one row per planned stop. Outcome is a fixed word, never free text. Deleted with the business.
create table visits (
    id integer primary key,
    business_id text not null references businesses(id) on delete cascade,
    planned_for text not null,  -- YYYY-MM-DD
    outcome text check (outcome in ('visited', 'not_there', 'interested', 'not_interested', 'do_not_contact')),
    visited_at text
);
create index visits_business on visits(business_id);
create index visits_day on visits(planned_for);
