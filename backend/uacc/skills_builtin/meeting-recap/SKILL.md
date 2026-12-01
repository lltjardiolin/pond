---
name: meeting-recap
description: Use when the owner asks to write up a meeting or call from their notes. You list the decisions, who owns what and the next steps, save them as a Document, and write a recap email as a draft.
---
# Meeting recap

A recap has three parts: what was decided, who owns each task, and what happens next. It is saved as a Document,
and a short recap email is saved as a draft in Pond for the owner to check.

## Steps

1. Settle the venture first. Use the lead's venture when the meeting was with a lead, else the venture of the
   agent or product the owner names. If neither tells you, ask the owner one short question that names the active
   ventures Pond lists, for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not
   this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Get the notes. Use the notes in the owner's message. If they name a Document, open it with read_document.
   If the notes are in a file they attached in Chat, ask them to paste them here or save them as a Document first.
4. If there are no notes, ask the owner for them in one line and stop.
5. Pull out the decisions: what was agreed, in one line each.
6. Pull out the tasks: each with one owner and a due date if the notes give one. Write "owner to confirm" or
   "date to confirm" when they do not.
7. Pull out the next steps: the next meeting, what each side sends, what waits on whom.
8. Write down open questions: anything the notes leave unclear.
9. Save the recap with save_document, title "Recap · <venture> · <meeting or company> · <date>", in this order:
   Decisions, Tasks (owner, due), Next steps, Open questions.
10. Write the recap email: a thank-you line, the decisions, the tasks with owners, the next step. At most
    twelve lines.
11. Save it with draft_email to the people the owner names. If they name nobody, ask them who should get it.
12. Answer the owner in a few lines: where the recap is, who the draft is to, its MD: id, and any point marked
    "to confirm".
13. When the owner says the draft is ready, make its Send card with send_email and that MD: id. Never before.

Never add a decision or a task the notes do not hold. If two notes disagree, list both under Open questions.

## Tools

- read_document: the notes, when the owner saved them as a Document.
- save_document: the recap.
- draft_email: the recap email, as a draft.
- send_email: the Send card for the draft, only when the owner says they are ready.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- The recap email is a draft saved in Pond, with its MD: id in your answer. It is not a card yet.
- A Send card is made with send_email only when the owner says the draft is ready. Nothing goes out without their tap.
- The recap itself is saved as a Document marked as written by the orchestrator.
