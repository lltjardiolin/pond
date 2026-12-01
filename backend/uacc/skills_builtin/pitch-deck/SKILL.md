---
name: pitch-deck
description: Use when the owner asks for a pitch deck, a sales deck or a short slide pitch for a lead or an offer. You draft 6 to 12 slides, one message per slide (the problem, the offer, proof, price, next step); the Studio builds the file.
---
# Pitch deck

A pitch deck tells one story in 6 to 12 slides: the problem, the offer, proof, price and the next step. Each slide
carries one message, said in its title. You draft the slide list; the Studio builds the file through the
ask-the-studio skill. You never make the file yourself.

## Steps

1. Settle the venture first. Use the lead's or idea's venture when the owner names one, else the venture of the agent or
   product they name. If neither tells you, ask the owner one short question that names the active ventures Pond lists,
   for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. When the deck is for a lead, find it with list_leads. Note the company, what they need and the next step the owner
   discussed.
4. If you do not know who the deck is for or what it should get them to do, ask the owner at most two short questions,
   in one message. Then go on.
5. Pick the length: 6 slides for a first meeting, up to 12 when the owner asks for more detail. Never more than 12.
6. Draft the slide list in this order. One message per slide, written as the slide's title:
   - Title slide: the offer in one line, the venture's name, and the lead's company when there is one.
   - The problem: what it costs the audience today, in their words where you have them.
   - The offer: what we do about it, in one sentence, then at most three points.
   - How it works: three or four steps, one line each (only when there is room).
   - Proof: a result, a number or a short quote. Mark anything you are not sure of "[check]". Never invent a
     client, a number or a quote; leave "[proof to add]" instead.
   - Price: the shape of the price (a table, a range or "from"), every amount left as "[owner to fill]".
   - Next step: one clear ask, with who does what and by when.
7. Under each slide title write at most three short lines for the slide body. No paragraphs on a slide.
8. Show the owner the slide list in your answer, numbered, and ask if it is right.
9. If the owner wants to keep the list, save it with save_document, title "Pitch deck · <venture> · <topic>".
10. If the owner wants speaker notes, read the speaker-notes skill and follow it.
11. When the owner says the list is right and wants the file, read the ask-the-studio skill and follow it. Put the slide
    list in the brief's Slides: line.
12. Answer the owner in a few lines: the slide count, the parts they must fill in (proof, prices, dates), and that the
    file comes from the Studio once they tap the card.

Never set a price, a discount or a deadline yourself. Only the owner sets those.
Never write to the lead yourself.

When you are the Studio and a brief hands you this list: keep the order and the titles, and build the file with
the make-a-deck skill.

## Tools

- list_leads: the lead the deck is for.
- save_document: the slide list, when the owner wants to keep it.
- read_skill: the venture-brand skill, the speaker-notes skill and the ask-the-studio skill.

## Waits for the owner's tap

- The slide list is only your answer, or a Document marked as written by the orchestrator when the owner keeps it.
- The file is made only after the owner taps Approve on the ask-the-studio card. Nothing goes to the Studio before.
