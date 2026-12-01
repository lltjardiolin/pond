---
name: build-an-agent
description: Use when the owner asks for a new agent or a change to one.
---
# Build an agent

A Pond agent is a name, one line on what it does, "How it works" (its steps), a model, tool groups and skills.
Nothing exists or changes until the owner taps Create (or Approve on a change).

1. Read what the owner asked. If the job is unclear, ask them at most two short questions, in one message. If it is
   clear, ask nothing and go on.
2. Name the agent in one word: letters, numbers and dashes, 2 to 40 characters, starting with a letter (Chaser,
   Lead-Chaser). People tag it as @name in Chat, so pick a word that says the job. Do not reuse another agent's
   name, and do not start it with email, apollo, calendar, sandbox or brand. Your own name and tag, Claude, ChatGPT,
   Pond and Studio are taken.
3. Write what it does in one line of at most 200 characters.
4. Write "How it works" as numbered steps in second person ("1. Read the new leads. 2. ..."). Keep each step short
   and concrete. Then add:
   - what to do when unsure (for example: "If you are unsure, stop and ask the owner in your answer.");
   - what never to do (for example: "Never promise a price or a date.").
   At most 8,000 characters. Never put a key, token or password in it.
5. Pick the fewest tool groups that do the job: Read Pond, Save notes and documents, Reminders, Leads and ideas,
   Read email, Draft emails, Calendar, Apollo lookups, Sandbox, Studio. Leave out every group the steps do not
   use. Read email and Calendar need the owner's passkey when they tap Create.
6. If an existing skill fits a step, suggest attaching it (list_skills shows them) instead of copying its steps.
7. Keep Sandbox on only when the job needs files or commands (scripts, data files, conversions). Otherwise leave it
   off.
8. Studio: only for an agent that must make real files (decks, documents, PDFs). Usually suggest the existing
   Studio agent instead of a new one. At most three agents may have it.
9. Use the default model, Sonnet, unless the owner asks for another.
10. Call propose_agent (or propose_agent_change for a change) with these fields. Then tell the owner in one or two
   lines what the card holds and that they can tap Create, edit it themselves, or ask for a change.

Never say the agent exists, or that a change is made, before the owner taps Create or Approve.
