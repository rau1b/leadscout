-- Show & close (Phase 4 Step 2): tasks and notes per lead. Both cascade with businesses, so forget() removes them.
-- created_at on tasks is for the lead's timeline; due_at is 'YYYY-MM-DD' or 'YYYY-MM-DDTHH:MM', India time.
create table tasks (
    id integer primary key,
    business_id text not null references businesses(id) on delete cascade,
    due_at text not null,
    text text not null,
    created_at text not null,
    done_at text
);
create index idx_tasks_open on tasks(done_at, due_at);
create index idx_tasks_business on tasks(business_id);

create table notes (
    id integer primary key,
    business_id text not null references businesses(id) on delete cascade,
    body text not null,
    created_at text not null
);
create index idx_notes_business on notes(business_id, created_at);
