# India outreach rules

The rules LeadScout follows, and enforces in code where it can. This is not legal advice. Rules change, so re-check the sources before you scale up.

Last checked: 21 Nov 2026.

## Channel by channel

| Channel | Verdict | Why |
|---|---|---|
| Email | **Primary cold channel** | India has no CAN-SPAM-style email law. The risks are deliverability and reputation, not a regulator |
| In-person visit with a printed audit | **Best for local shops** | No regulation, and it converts well with small Indian businesses |
| WhatsApp | **Manual, low volume, at your own risk** | Meta's policy requires opt-in before a business messages someone. Cold messages break it, and blocks/reports get the number restricted |
| Phone call | **Only after they reply** | TRAI: promotional calls must come from a registered 140-series number. Unregistered 10-digit numbers get barred, then disconnected and blacklisted |
| SMS | **Not supported** | Commercial SMS needs DLT registration (entity, header, templates). Not worth it for this |

### Email

- Send from **one separate Gmail account** used only for outreach, through the existing Gmail API. Run `leadscout gmail-login` again about once a week: logins made while the Google login setup is in Testing mode expire after 7 days. Never use several Gmail accounts to send more.
- An own outreach domain (e.g. `getyourname.in` rather than your main one) is optional and for later, on Google Workspace; choose "Internal" in the Google login setup so logins don't expire. Not Zoho Mail or Proton: their terms ban unsolicited or bulk email.
- Set up **SPF, DKIM and DMARC** before the first send. Gmail and Yahoo reject or spam-folder mail without them.
- **Warm up** new inboxes: start around 10/day and stay under ~30–40/day per inbox.
- Every email carries your real name, business name, city, phone number and a plain opt-out line ("Reply 'no' and I won't email again").
- Send one email plus at most one follow-up. Stop on any reply that says no.
- Contact email comes only from the business's own website or listing, never from guessed or bought lists.
- Enforced in code: daily cap per inbox, follow-up limit, suppression check, and a `List-Unsubscribe` header whose button adds the sender to the opt-out list on the next inbox check.

### WhatsApp

- Meta's WhatsApp Business policy requires opt-in before you message someone. A cold first message breaks it however polite it is. Every block or report lowers the number's standing, and enough of them get it restricted or banned.
- So LeadScout **never automates WhatsApp**: no bulk senders, no WhatsApp Web bots, no Cloud API for cold leads. It only builds a `wa.me/91XXXXXXXXXX?text=…` link for a message you choose to send yourself.
- If you use it anyway:
  - Use a **separate WhatsApp Business number**, never your personal one.
  - Send at most ~15–20 new chats a day, one message each, no follow-up spam.
  - Write a personal, specific message (the pitch is built for this), never a broadcast.
  - Stop at the first "no" and add them to the suppression list.
- After a business replies, WhatsApp becomes a normal, safe channel for the conversation.
- The WhatsApp Business **API** is for customers who opted in. Marketing templates cost about ₹0.86 per delivered message in India. Not useful for cold leads.
- Enforced in code: WhatsApp links only for mobile numbers, never for a number on the opt-out list, and at most `whatsapp_daily_cap` new chats opened a day (20 by default).

### Phone calls

- Under TRAI's TCCCPR (amended Feb 2025, tightened again in 2026), promotional calls must come from a registered **140-series** number. Calls and SMS from ordinary 10-digit numbers count as unregistered telemarketing.
- Complaints against an unregistered sender lead to its outgoing services being barred for 15 days on the first violation. Repeat violations mean **every number in the sender's name is disconnected for a year and blacklisted**.
- Practical rule: **don't cold call from your SIM.** Call only when the business replied or asked you to.
- LeadScout has no dialer and never will.

### Timing

- Send only between **10:00 and 19:00 IST, Monday to Saturday**, and avoid major festival days. This is good practice, not law. `leadscout send` enforces the window in `config.toml` (10:00–17:00 by default) and skips every date in `skip_dates`. Festival dates move each year, so add your region's to `skip_dates` yourself.

## Data and privacy

### DPDP Act 2023 and DPDP Rules 2025

- The Rules were notified in **November 2025** and are phased in. Most obligations on data fiduciaries (notice, consent, security, retention, breach reporting) apply about **18 months later, around 13 May 2027**.
- Section 3(c)(ii) of the Act excludes personal data that the person **made public themselves**. Contact details a business owner published on their own website or public listing likely fall under it. Don't lean on that alone, and design as if the Act applies:
  - Collect the minimum: business name, category, address, public phone, public email, website. No personal social profiles, no home addresses.
  - Store locally only. Never sell, share or upload lead lists.
  - **Opt-outs are permanent and immediate.** A clear "no" puts the email (and the phone, for a reply) on the suppression list. Because an opt-out is forever, only two kinds of reply count:
    - a request to stop, anywhere in the reply: "unsubscribe", "remove me/us", "remove my email/number", "stop emailing/sending/contacting", "don't/do not/never email/contact/message me/us";
    - a reply that is only a "no": once no-words ("no", "nope", "not interested", "not now", "no need", "we don't need a website", "nahi", "abhi nahi", "nahi chahiye", "zaroorat nahi"), politeness and a greeting are removed, nothing is left. A signature after a blank line is ignored.

    So "No thanks", "Hi sir, not interested." and "Abhi nahi" are opt-outs, while "No, all good. Thanks!" and "Not interested in SEO. But a new site, yes." stay replies for you to read. The `List-Unsubscribe` button always counts. A won lead is never opted out automatically.
  - Delete on request: `leadscout forget <phone|email>` removes all their data, from the live database and from every backup in `data/backups/`, and keeps only a hashed suppression entry (in the backups too, so a restored copy still blocks them). If a backup can't be opened, the command names it so you can delete it by hand. `leadscout restore` re-applies the opt-out list after restoring: forgotten businesses are deleted and opted-out leads are marked opted out, so a restore never brings back someone who opted out or was forgotten.
  - Retention: businesses you never contacted are deleted after 90 days (`[retention]` in `config.toml`). The dashboard does this once a day when it starts; `leadscout purge` runs it by hand.
  - Backups in `data/backups/` (one a day, plus one before each upgrade) are deleted after 14 days (`[backups] keep_days`), so data the purge removes is gone from backups within that time too.

### Where the data comes from

- Businesses come from **Overture Maps** open data and from CSV files you collect yourself. LeadScout doesn't use the Google Places API and never scrapes Google Maps.
- Check Overture's licence and attribution terms before you publish or share anything built from its data.

## Pitch content rules (built-in templates and the `/pitch-today` command)

- Cite only numbers we measured (load time, score, missing HTTPS). Nothing made up, nothing exaggerated.
- No fake urgency ("offer ends today"), no fear claims ("Google will delist you"), no pretending to be Google or a customer.
- Be clear about who you are and that you're offering a paid service.
- Use a low-pressure call to action: a free mockup or a free audit report.
- Always include an opt-out line.

## Sources

- DPDP Rules 2025, phased rollout: [PIB](https://static.pib.gov.in/WriteReadData/specificdocs/documents/2025/nov/doc20251117695301.pdf), [YourStory](https://yourstory.com/2025/11/digital-personal-data-protection-dpdp-rules-2025-rollout-over-18-months)
- TRAI TCCCPR amendment (Feb 2025): [TRAI PR 11/2025](https://cms.trai.gov.in/sites/default/files/2025-02/PR_No.11of2025.pdf), [JSA summary](https://www.jsalaw.com/wp-content/uploads/2025/02/JSA-Prism-Telecommunications_February-2025_TCCCPR-amendments.Final_.pdf)
- TRAI 140-series for promotional calls (2026): [TRAI PR 91/2026](https://trai.gov.in/sites/default/files/2026-07/PR_No91of2026.pdf), [TRAI PR 119/2026](https://www.trai.gov.in/sites/default/files/2026-09/PR_No119of2026.pdf)
- WhatsApp opt-in requirement: [Meta: Get opt-in for WhatsApp](https://developers.facebook.com/documentation/business-messaging/whatsapp/getting-opt-in)
- WhatsApp India pricing: [Meta pricing](https://developers.facebook.com/docs/whatsapp/pricing), [MyOperator 2026](https://myoperator.com/blog/whatsapp-business-api-pricing-india-2026)
- Overture Maps data and licences: [Overture docs](https://docs.overturemaps.org/)
