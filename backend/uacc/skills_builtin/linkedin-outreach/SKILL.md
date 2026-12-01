---
name: linkedin-outreach
description: Use when the owner asks for LinkedIn messages to a lead: a connection note, a first message and a follow-up. You write all three and save them as a Document. Pond never posts or sends them; the owner copies them into LinkedIn themselves.
---
# LinkedIn outreach

Three short pieces for one person on LinkedIn: a connection note, a first message after they accept, and one
follow-up. They are saved as a Document. Pond never posts or sends anything on LinkedIn; the owner copies each piece
into LinkedIn themselves.

## Steps

1. Settle the venture first. Use the lead's venture when the owner names a lead, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Find the lead with list_leads. Note their role, company and how they came to the owner.
4. Pick one honest reason to connect: a shared interest, their work, a post the owner saw, a common contact. If you
   have none, ask the owner for one in one short question.
5. Write the connection note: at most 300 characters, no pitch, one reason, the owner's first name at the end.
6. Write the first message, for after they accept: at most 600 characters. Thank them, say one thing the venture
   does that fits their work, and ask one easy question.
7. Write one follow-up, for a week later if they do not reply: at most 400 characters, one new useful point, no
   guilt.
8. Under each piece, write its length in characters, so the owner can check it fits.
9. Save the three with save_document, title "LinkedIn outreach · <venture> · <person>".
10. Answer the owner in a few lines: the connection note in full, where the rest is, and that they paste each piece into
    LinkedIn themselves.

Never use the lead's private details from email in a LinkedIn note. Never claim a connection that is not real.
Never promise a price or a date.

## Tools

- list_leads: the person, their role and company.
- save_document: the connection note, the first message and the follow-up.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- Nothing here becomes a card or a draft: LinkedIn has no draft in Pond. The three pieces are saved as a Document
  marked as written by the orchestrator.
- The owner copies each piece into LinkedIn themselves, when they choose. Pond never posts or sends on LinkedIn.
