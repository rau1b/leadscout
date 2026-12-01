-- Reply sorting: one label per reply, set by the rules, by Claude (a suggestion only) or by a person (always wins).
create table reply_labels (
    gmail_id text primary key references replies(gmail_id) on delete cascade,
    label text not null check (label in ('interested', 'question', 'not_now', 'opt_out', 'bounce', 'auto_reply')),
    by text not null check (by in ('rule', 'claude', 'person')),
    labelled_at text not null
);
-- Replies saved before labels existed: their opt-outs and bounces were already decided by the rules.
insert into reply_labels (gmail_id, label, by, labelled_at)
select gmail_id, case kind when 'opted_out' then 'opt_out' else 'bounce' end, 'rule', coalesce(received_at, '')
from replies where kind in ('opted_out', 'bounced');
