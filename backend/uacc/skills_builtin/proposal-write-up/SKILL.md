---
name: proposal-write-up
description: Use when the owner asks for a proposal, a quote write-up or a statement of work for a lead. You write what the work covers, a price table for the owner to fill in, and the terms, saved as a Document.
---
# Proposal write-up

A proposal is short and clear: the lead's need in their words, what the work covers, a price table the owner fills in,
and the terms. It is saved as a Document. A Word file is made only through the ask-the-studio skill.

## Steps

1. Settle the venture first. Use the lead's venture when the owner names a lead, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Find the lead with list_leads. Note the company, the next step and what the owner already discussed.
4. If you do not know what the lead needs, ask the owner at most two short questions, in one message. Then go on.
5. Write the proposal in this order:
   - Title: "Proposal for <company>".
   - The need: two or three sentences, in the lead's words where you have them.
   - What we will do: a numbered list of the work, each item one line.
   - What is not included: a short list, so nobody is surprised later.
   - Timeline: phases with lengths ("Week 1 to 2: setup"). No fixed dates unless the owner gave them.
   - Price: a table with the columns Item, Quantity, Price, Total. Leave every amount as "[owner to fill]".
   - Terms: payment, start date, how changes are handled, how long the offer stands. Mark each "[check]".
   - Next step: one line on how to say yes.
6. Keep it to two pages at most. Short sentences. No hype.
7. Save it with save_document, title "Proposal · <venture> · <company>".
8. If the owner asks for a Word file, read the ask-the-studio skill and follow it. Do not make the file yourself.
9. Answer the owner in a few lines: where the proposal is, the parts they must fill in (prices, dates, terms), and any
   point you were unsure of.

Never put a price, a discount or a deadline in it yourself. Only the owner sets those.
Never write to the lead yourself.

## Tools

- list_leads: the lead and what the owner discussed.
- save_document: the proposal.
- read_skill: the venture-brand skill, and the ask-the-studio skill when the owner wants a Word file.

## Waits for the owner's tap

- Nothing here becomes a draft. The proposal is saved as a Document marked as written by the orchestrator; the owner
  fills in the prices and terms.
- A Word file goes to the Studio only through the ask-the-studio skill's card, which waits for the owner's tap.
