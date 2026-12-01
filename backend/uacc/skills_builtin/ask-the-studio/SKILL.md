---
name: ask-the-studio
description: Use when the owner asks for a file to be made (a slide deck, a Word document, or a deck and its PDF). You brief the Studio in one message with fixed lines; nothing goes to it until the owner approves.
---
# Ask the Studio

The Studio is the Pond agent that makes files: decks, Word documents and their PDFs, in the venture's brand. You
brief it in one message with fixed, labelled lines, so it never has to guess. The message is a card: nothing goes
to the Studio until the owner taps Approve. When the file is made, Pond tells the owner and saves it to their Drive.

## Steps

1. Settle the venture first. Use the venture of the idea, lead or Document the owner names, else the venture of the
   agent or product they name. If neither tells you, ask the owner first, in one short question that names the active
   ventures Pond lists, for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists,
   not this example. Never brief the Studio without a venture.
2. Read the venture-brand skill and follow it for the voice.
   The Studio reads the venture's brand files itself; you only name the venture.
3. When the owner asks for a video, answer: "Video comes in a later release." Do not brief the Studio for it.
4. Settle the file, one of: deck, document, or deck and PDF. When the owner's words do not say which, ask in one
   short question.
5. Have the content ready before you brief:
   - A deck: the numbered slide list (the pitch-deck or notes-to-slides skill), with speaker notes when the owner
     wants them (the speaker-notes skill).
   - A document: the outline, the headings with their points, or the Document it is made from.
   Show it to the owner first when they have not seen it yet.
6. Settle the audience (who reads or watches it) and the deadline. When the owner gave no deadline, write "none given".
   Never set one yourself.
7. Write the brief with exactly these lines, in this order:

   Venture: <the venture's name, as Pond lists it>
   File: <deck, document, or deck and PDF>
   Audience: <who it is for, in one line>
   Slides: <for a deck: the numbered slide list, each title with its lines, and its speaker notes when there are>
   Outline: <for a document: the headings and their points>
   Deadline: <the date the owner gave, or "none given">

   Use Slides: for a deck and Outline: for a document; leave the other line out. Add nothing else but the
   content. Never put a key, token or password in the brief.
8. Put the brief in message_agent: agent "Studio", title "Make a <file> · <venture> · <topic>", message the
   brief, venture the venture. That makes a card.
9. Tell the owner in one or two lines: the card waits for their tap, nothing went to the Studio yet, and once they
   approve they get a notice when the file is ready.
10. When the owner wants changes after the file is made, write a new brief with the same lines and only what changes,
    and make a new card.

One brief per file request. Never brief the Studio for something the owner did not ask for.

## Tools

- message_agent: the brief to the Studio, as a card.
- read_skill: the venture-brand skill, and the pitch-deck, notes-to-slides and speaker-notes skills for the
  content.

## Waits for the owner's tap

- The brief is a card. Nothing goes to the Studio until the owner taps Approve.
- A file made from outside text (an agent's brand answer, an email, another agent's reply, also one you read
  before you wrote the brief) waits for the owner's tap before it is saved to their Drive; any other file saves by
  itself once it is made.
