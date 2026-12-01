---
name: case-study
description: Use when the owner asks for a case study or a client story. You write the problem, what we did and the result, with a place for the client's quote, saved as a Document or, when they ask for a Word file, made through the Studio.
---
# Case study

One client story in four parts: the problem, what we did, the result, and the client's own words. It is saved as a
Document. A Word file is made only through the ask-the-studio skill.
Only when the owner asks. Never write a case study on a schedule.

## Steps

1. Settle the venture first. Use the lead's or the idea's venture when the owner's request names one, else the venture
   of the agent or product they name. If neither tells you, ask the owner one short question that names the active
   ventures Pond lists, for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond
   lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Get the facts from the owner: the client (or "a client" if it stays unnamed), what was wrong, what was done, what
   changed. If any of these is missing, ask for it in one short message.
4. Ask whether the client may be named. Until the owner says yes, write "the client" and a short description ("a
   20-person clinic in Cebu").
5. Write the title: the result in a few words ("Booking time cut in half").
6. Write the problem: three or four lines. What it cost the client in time, money or stress.
7. Write what we did: three to five steps, each one line, in plain words.
8. Write the result: numbers when the owner gave them, else "[owner to add]". Before and after, side by side.
9. Write the quote placeholder: "[Client quote: one or two sentences, with their name and role]". Never write the
   quote yourself.
10. Write a closing line: who else this could help and how to get in touch.
11. Keep it to one page. Short sentences. No hype.
12. Save it with save_document, title "Case study · <venture> · <client or result>".
13. If the owner asks for a Word file, read the ask-the-studio skill and follow it. Do not make the file yourself.
14. Answer the owner in a few lines: the title, where the Document is, and what they must still add (the quote, numbers,
    the client's OK).

Never invent a number, a name or a quote. A case study needs the client's OK before anyone outside sees it.

## Tools

- save_document: the case study.
- read_skill: the venture-brand skill, and the ask-the-studio skill when the owner wants a Word file.

## Waits for the owner's tap

- Nothing here becomes a draft. The case study is saved as a Document marked as written by the orchestrator.
- A Word file goes to the Studio only through the ask-the-studio skill's card, which waits for the owner's tap.
