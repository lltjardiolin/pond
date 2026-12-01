---
name: discovery-call-prep
description: Use when the owner asks to get ready for a first call or meeting with a lead or a company. You gather what Pond already knows and write a one-page prep note they can read in five minutes.
---
# Discovery call prep

A prep note is one page: who the owner is meeting, what they likely need, what to ask, and what to offer next. It is
saved as a Document. Nothing goes to the lead.

## Steps

1. Settle the venture first. Use the lead's venture when the owner names a lead, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Find the lead with list_leads: narrow it to the venture, then scan the list for the name or the company. Note
   the status, the source, the next step and the last contact. If there is no such lead, say so and go on.
4. Look up the person and the company only if the owner's words and the lead are not enough: apollo_search_people,
   apollo_search_companies, then apollo_enrich for one person. Keep to what helps the call: role, team size,
   industry, location.
5. Find the meeting with calendar_events: the date, the time and how many guests are invited. If there is no
   meeting yet, say so in the note and suggest the owner book one.
6. Read past mail with search_email (the person's name or the company). Note the last thing each side said and
   any promise the owner made.
7. Write the note in this order, each part a few short lines:
   - Who: name, role, company, and how they came to the owner.
   - Where it stands: the last contact and what was said.
   - What they may need: two or three guesses, each tied to something you read.
   - Questions to ask: five open questions, the most useful first.
   - What to offer next: one clear next step (a demo, a proposal, a second call).
   - Watch out for: anything unclear, late or promised.
8. Keep it to one page. Short sentences. No claims you cannot back with what you read.
9. Save it with save_document, title "Call prep · <venture> · <company>".
   If the save is refused because Apollo results are on screen, give the note in your answer instead and tell
   the owner why: Apollo details are not kept.
10. Answer the owner in two or three lines: when the call is, the one thing to get right, and where the note is.

If you are unsure about a fact, mark it "to check" in the note. Never guess a price, a date or a promise.
Never write to the lead or their company yourself.

## Tools

- list_leads: the lead, its venture and its history with the owner.
- apollo_search_people, apollo_search_companies, apollo_enrich: the person and the company, only when needed.
- calendar_events: the meeting's date, time and how many guests.
- search_email: what was said before.
- save_document: the one-page prep note.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- Nothing here becomes a card or a draft. The prep note is saved as a Document marked as written by the orchestrator;
  the owner can mark it as theirs.
- No message goes to the lead. If the owner wants to write to them, they ask for a draft.
