# Contracts between the tracks

The interfaces between Find & qualify (Jason) and Show & close (rau1b); see [TRACKS.md](TRACKS.md). This table is copied word for word from both plans in [docs/plans/](plans/).

| # | Contract | Owner | The other side uses it to | Fallback if the owner hasn't built it yet |
| --- | --- | --- | --- | --- |
| C1 | `demos` table: business_id, slug, template, url (null until published), built_at, expires_at, first_viewed_at, view_count. Cascades on business delete. | rau1b (exists, PR #6) | Jason: put the demo link in a pitch only when `url` is set and `expires_at` is in the future; treat `first_viewed_at` as a buying signal in scoring and follow-ups | No row or null `url`: no link, no signal |
| C2 | `audits.screenshot_path`: mobile screenshot image (JPEG from PageSpeed, or PNG) of the lead's current site, path relative to the data folder, may be null | Jason (Phase 1, Step 4) | rau1b: the "before" half of before/after images | Null or missing column: rau1b takes his own screenshot with Playwright |
| C3 | `businesses.basic_category`: Overture's plain category label | Jason (Phase 1, Step 1) | rau1b: choose the demo template | Missing column or null: use `category` and `category_path` |
| C4 | One-click unsubscribe. Jason's emails carry `List-Unsubscribe` with a mailto always, plus `<[preview] base_url>/u/<token>` when that setting exists. Jason owns table `unsubscribe_tokens(token primary key, business_id, created_at)` and `outreach.unsubscribe.resolve(con, token) -> business_id or None`. | Jason (Phase 3, Step 2) | rau1b: the preview host's `/u/<token>` route stores tokens; `leadscout demos sync` calls `resolve()` then `compliance.opt_out_business(con, business_id, "unsubscribe link")` | If the import fails, sync keeps the tokens queued and logs it. No https links are sent before Jason builds it, so none arrive |
| C5 | `compliance.opt_out_business(con, business_id, reason)`: opts out that lead's email and phone, sets status `opted_out` (never for a won lead) | Jason (Phase 1, Step 0) | rau1b: unsubscribes and "stop" clicks from the preview host | None needed after Step 0 |
| C6 | Lead statuses. Jason sets new, drafted, approved, contacted, replied, send_failed, opted_out, bounced, excluded, hidden. rau1b sets meeting, proposal, won, lost, and only from replied, meeting or proposal. Jason's code never moves a lead out of meeting, proposal, won or lost, except to opted_out or bounced. Replies keep being checked for meeting and proposal leads. | both | Shared lead flow | rau1b adds `meeting` and `proposal` to `db.STATUSES` (one line); Jason's Step 0 makes reply checking include them |
| C7 | Events (`db.log_event`). Jason writes: audit_done, findings_updated, pitch_drafted, pitch_sent, reply_received, reply_labelled, opted_out, settings_changed, visit_logged, whatsapp_opened. rau1b writes: demo_built, demo_published, demo_viewed, demo_expired, proposal_sent, proposal_accepted, invoice_sent, invoice_paid, stage_changed, task_done. Actor is system, dashboard, cli or preview-host. `data_json` never holds an email, phone number or message text. | both | Timeline and analytics | An unknown event type is ignored by readers |
| C8 | Forget. `compliance.forget()` deletes businesses; the `demos` rows cascade; rau1b's single `demos.remove_orphans(con)` call inside it removes local pages; rau1b's next sync takes forgotten or expired demos off the preview host | Jason (function), rau1b (the one call, sync) | Delete-on-request reaches every copy | None |
| C9 | Config sections. Jason: sender, pitch, sending, scoring, retention, backups, enrich, outreach. rau1b: preview, demos, billing. | both | Settings and defaults | Missing section: code uses defaults |
| C10 | Dashboard: each new area is its own `web/<area>.py`, one import line in `app.py`, one nav link in `base.html`. Migrations: next free number at merge time. | both | No clashes in shared files | Not applicable |

Changing a contract is the only time you must message rau1b first. Everything else, you decide.

## C1 details: the `demos` table (rau1b)

Added by migration `0004_demos.sql`. One row per business: rebuilding a demo replaces the old row and page.

| Column | Meaning |
|---|---|
| `business_id` | `references businesses(id) on delete cascade`, so `forget` and the retention purge remove demos too |
| `slug` | the demo's path on the preview host |
| `template` | which demo template was used |
| `url` | the full preview link put in a pitch; null until the page is on the preview host |
| `built_at` | when it was built (ISO time, IST) |
| `expires_at` | when the preview host takes it down |
| `first_viewed_at` | first time the business opened it, or null |
| `view_count` | how many times it was opened |

- **Readers:** Jason's pitch and scoring code may use a demo's `url` and views, but only if the table exists. Check with `select 1 from sqlite_master where type = 'table' and name = 'demos'`. Find & qualify must keep working without it.
- **Privacy:** a demo page holds the business's details on the preview host. When `leadscout forget` deletes a business, its demo pages must come off the preview host too, not only out of the table. Show & close provides that.

## C7 details: events written so far

- Find & qualify: `opted_out` (from `compliance.opt_out_business`); `audit_done` (data: `site_class`) and `findings_updated` (data: `codes`, `count`), from each audit; `visit_logged` (data: `outcome`), from the visit planner; `whatsapp_opened` (data: `section`), when a WhatsApp chat is opened; `reply_labelled` (data: `label`, `by`), when the rules, Claude or you label a reply.
- Show & close: `demo_built`, `demo_published` and `demo_expired` (data: `template`); `demo_viewed` (actor `preview-host`, no data); `stage_changed` (data: `from`, `to`, the two lead statuses only); `task_done` (no data: never the task text); `proposal_sent` (data: `package_id`); `proposal_accepted` (actor `preview-host`, no data).
- Shared: `settings_changed` (data: the changed key names).

The other types in C7 are planned. When you start writing one, add it to this list in the same PR.
