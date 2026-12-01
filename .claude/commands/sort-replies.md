---
description: Suggest labels for unsorted LeadScout replies from data/replies_to_sort.json (uses your Claude Pro plan, no API cost)
---

Suggest a label for each reply in `data/replies_to_sort.json`.

If the file is missing or `replies` is empty, tell me to run `.venv/Scripts/leadscout replies export` first and stop.

These are answers from Indian local businesses to a cold email offering a website. Many mix English and Hindi (Hinglish). For each reply, read its `subject` and `body` and pick exactly one label from `labels`:

- `interested`: wants to know more. Asks the price or rate ("how much", "kitna", "rate kya hai"), asks for a call or a number, or says send, share, yes, haan, interested.
- `question`: asks something without saying yes or no yet (who are you, what does it include, where are you based).
- `not_now`: not at this time but not a clear no ("busy this month", "later", "after Diwali", "abhi nahi, baad mein").
- `opt_out`: a clear no or a request to stop ("not interested", "don't email us", "remove me"). This is only a suggestion: I confirm it myself.
- `bounce`: an automatic message saying the email could not be delivered.
- `auto_reply`: an automatic answer (out of office, "we received your message", holiday notice), not a person.

Rules:
- Judge only what the reply says. If it's unclear, prefer `question` over `interested`, and never guess `opt_out` unless the person said no.
- Don't copy the message text into anything else, and don't contact anyone.

Write `data/replies_sorted.json` as a JSON array, one item per reply:
`[{"gmail_id": "<gmail_id>", "label": "<label>", "reason": "<one short line: why>"}]`

Then run `.venv/Scripts/leadscout replies import` and tell me how many were stored and how many were opt-out suggestions waiting for my Confirm on the Replies page. Nothing is applied until I confirm or change it there.
