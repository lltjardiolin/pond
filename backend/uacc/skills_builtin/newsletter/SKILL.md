---
name: newsletter
description: Use when the owner asks for a newsletter or an email update to their list. You write the sections and three subject lines, save it as a Document, and save it as a mail draft when a mail account is on.
---
# Newsletter

One issue: three subject lines to pick from, a short opening, three or four sections and a sign-off. It is saved as
a Document, and as a mail draft in Pond when the owner has a mail account on. Nothing goes out until the owner taps
Send. Only when the owner asks. Never write an issue on a schedule.

## Steps

1. Settle the venture first. Use the idea's venture when the owner's request names one, else the venture of the agent
   or product they name. If neither tells you, ask the owner one short question that names the active ventures Pond
   lists, for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this
   example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Settle what this issue is about. Use the topics the owner gave. If they gave none, ask them for one to three, in one
   short message.
4. Write three subject lines, each at most 50 characters: one plain, one with a number, one with a question.
5. Write the preview line: at most 90 characters, what the reader gets from opening it.
6. Write the opening: two or three lines, warm and direct, no "Hope you are well".
7. Write three or four sections, each with:
   - A short heading.
   - Three to five lines: one point, one example, one thing the reader can do.
   - A link placeholder "[link]" when the section points somewhere.
8. Write one call to action near the end: one line and the button text.
9. Write the sign-off with the owner's name and an unsubscribe line placeholder "[unsubscribe link]".
10. Keep the whole issue readable in two minutes: at most 400 words.
11. Save it with save_document, title "Newsletter · <venture> · <topic>", the three subject lines at the top.
12. If a mail account is on, also save it with draft_email, to the address the owner names, with your best subject
    line. If no mail account is on, skip this step and say so.
13. Answer the owner in a few lines: the three subject lines, where the Document is, and the draft's MD: id if you
    made one.
14. When the owner says the draft is ready, make its Send card with send_email and that MD: id. Never before.

Never make up a statistic, a client or an event. Never add a person's address the owner did not give.

## Tools

- save_document: the issue with its three subject lines.
- draft_email: the issue as a mail draft, only when a mail account is on.
- send_email: the Send card for the draft, only when the owner says they are ready.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- The mail draft, if made, is saved in Pond with its MD: id in your answer. It is not a card yet.
- A Send card is made with send_email only when the owner says the draft is ready. Nothing goes out without their tap.
- The issue is saved as a Document marked as written by the orchestrator.
