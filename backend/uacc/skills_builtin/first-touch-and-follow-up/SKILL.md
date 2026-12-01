---
name: first-touch-and-follow-up
description: Use when the owner asks to write a first message to a lead, or to plan how to follow up when they go quiet. You write the first email and three follow-ups as drafts, and set a reminder for each follow-up.
---
# First touch and follow-up

One first email and a ladder of three follow-ups, each saved as a mail draft in Pond. A reminder tells the owner when
each follow-up is due. Nothing goes out until the owner taps Send on a card.

## Steps

1. Settle the venture first. Use the lead's venture when the owner names a lead, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Find the lead with list_leads. Note who they are, how they came in, and the last contact. If the last contact
   is newer than the owner's last message to them, they may have replied: ask the owner before you write the ladder.
4. Get the address. Use the one the owner gives you. If they give none, ask them for it in one line and stop.
5. Pick one reason to write, tied to the lead: something they said, asked for, or work they are doing. If you
   have no reason, ask the owner for one instead of inventing it.
6. Write the first email:
   - A subject of at most eight words, plain, no tricks.
   - Three to five short sentences: why the owner is writing, one thing the venture does that fits, one question.
   - One clear ask, small and easy to say yes to (a 15-minute call, a reply).
7. Write three follow-ups, each shorter than the one before:
   - Follow-up 1, in 3 days: a short nudge that adds one useful point.
   - Follow-up 2, in 10 days: a different angle (a short example, a result, a question).
   - Follow-up 3, in 24 days: a polite close ("This is my last note on this; reply anytime.").
   Each follow-up is a reply in spirit: same subject with "Re:", no guilt, no pressure.
8. Save each of the four with draft_email, to the lead's address, from the owner's account. Each one returns its
   MD: id.
9. Set one reminder per follow-up with create_reminder, due "in 3 days", "in 10 days" and "in 24 days" from
   today. Put that draft's MD: id in the text, for example "Follow up with Rosa: draft MD:1234 (2 of 4)".
10. Answer the owner in a few lines: each draft's subject and MD: id, when each reminder is due, and that you make the
    Send card only when they say they are ready.
11. When the owner says a draft is ready, make its Send card with send_email and that MD: id. Never before.

If the owner says the lead has already replied, do not write the ladder. Offer a reply draft instead.
Never promise a price, a date or a result in a draft.

## Tools

- list_leads: who the lead is and the last contact.
- draft_email: the first email and the three follow-ups, each a draft.
- send_email: the Send card for a draft, only when the owner says they are ready.
- create_reminder: one reminder per follow-up.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- The four drafts are saved in Pond, each with its MD: id in your answer. None is a card yet.
- A Send card is made with send_email only when the owner says a draft is ready. Nothing goes out without their tap.
- The three reminders are the owner's own; they only tell them when a follow-up is due.
