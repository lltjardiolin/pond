---
name: speaker-notes
description: Use when the owner asks for speaker notes or a talk track for a deck. You write one paragraph per slide, timed in seconds, and the seconds add up to the talk length.
---
# Speaker notes

Speaker notes are what the owner says while a slide is up: one paragraph per slide, in their voice, each with its time
in seconds. The times add up to the talk length exactly. The notes go into the deck's notes when the Studio builds
it.

## Steps

1. Settle the venture first. Use the venture of the deck, lead or idea the owner names, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, spoken voice.
3. Get the slide list: the one in this conversation, or the Document the owner names (find it with search_documents and
   read it with read_document).
4. Get the talk length. When the owner did not say it, ask one short question: "How long is the talk?" Turn it into
   seconds (5 minutes is 300 seconds).
5. Share the time out:
   - Give the title slide and the next-step slide 15 to 30 seconds each.
   - Share the rest by weight: a slide with a story or a number gets more, a slide with one line gets less.
   - Use whole seconds, at least 10 per slide.
   - Add them up. When the sum is not the talk length, move the difference to the longest slide. Check again.
6. Write one paragraph per slide:
   - About 2 spoken words per second (a 40-second slide is about 80 words).
   - Say what is not on the slide: the example, the reason, the question to ask the room.
   - Open the first slide with who the owner is and why they are here. Close the last with the one ask.
   - Short sentences that read aloud well. No hype.
7. Lay it out like this, one block per slide:
   "Slide 3 · The problem · 40 seconds", then the paragraph.
8. End with one line: "Total: <sum> seconds (<talk length>)". The sum is the talk length.
9. If the owner wants to keep it, save it with save_document, title "Speaker notes · <venture> · <topic>".
10. When the deck goes to the Studio, the notes go in the brief with each slide (the ask-the-studio skill).

Never put a fact in the notes that is not on the slide or in what the owner gave you. Mark a guess "[check]".

When you are the Studio and a brief hands you these notes: put each paragraph in its slide's speaker notes,
unchanged.

## Tools

- search_documents: find the deck's Document.
- read_document: read the slide list.
- save_document: the notes, when the owner wants to keep them.
- read_skill: the venture-brand skill, and the ask-the-studio skill.

## Waits for the owner's tap

- The notes are only your answer, or a Document marked as written by the orchestrator when the owner keeps them.
- They reach the Studio only inside an ask-the-studio card, after the owner taps Approve.
