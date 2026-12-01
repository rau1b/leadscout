-- One-click unsubscribe (contract C4): one random token per lead, made when its first email is sent. Deleted with the business.
create table unsubscribe_tokens (
    token text primary key,
    business_id text not null references businesses(id) on delete cascade,
    created_at text not null
);
create unique index unsubscribe_tokens_business on unsubscribe_tokens(business_id);
