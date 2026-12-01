---
name: social-posts
description: Use when the owner asks for social media posts or a reel script on a topic, for LinkedIn, Facebook, Instagram or TikTok. You write 3 to 5 posts (or one reel script) with hooks, hashtags and a posting order, save them as a Document and offer each as an Idea.
---
# Social posts

For one topic: 3 to 5 posts, or one short reel script, each with a hook and hashtags, and the order to post them
in. They are saved as one Document, and each post is offered as an Idea. The owner posts them themselves.
Only when the owner asks. Never plan or write posts on a schedule.

## Steps

1. Settle the venture first. Use the idea's venture when the owner's request names one, else the venture of the agent
   or product they name. If neither tells you, ask the owner one short question that names the active ventures Pond
   lists, for example: "For which venture: ORBIT, NORTHWIND or Contoso?" Use the ventures Pond lists, not this
   example.
2. Read the venture-brand skill and follow it for the voice.
   If it has no brand note for this venture yet, write in a plain, neutral voice.
3. Settle the topic and the channel. If the owner named neither, ask both in one short message. LinkedIn is the
   default for business topics.
4. Settle the format: posts (3 by default, at most 5) or one reel script. Use what the owner asked for.
5. For each post, write:
   - A hook: the first line, at most 12 words, that makes a busy reader stop.
   - The body: three to six short lines. One idea per post. A concrete detail, not a slogan.
   - A call to action: one line (comment, message, visit, book a call).
   - Hashtags: three to five, specific to the topic, no made-up brand tags.
6. For a reel script, write instead:
   - A hook for the first three seconds, spoken and on screen.
   - Three to five scenes: what is said, what is shown, about how long.
   - The closing line and the on-screen call to action. Keep the whole reel under 45 seconds.
7. Vary the posts: one that teaches, one that shows proof, one that asks a question, one that tells a short story.
8. Give a posting order: which post first and why, one line each, with a suggested gap (for example two days).
9. Check every claim. If a post needs a number or a client name you do not have, write "[owner to add]".
10. Save them with save_document. For LinkedIn, title "LinkedIn posts · <venture> · <topic>". For any other
    channel, title "Posts · <venture> · <topic>".
11. Offer each post as an Idea with save_idea, once per post: the hook as the title, kind "money", "Post on
    <channel>" as the next step, the venture, and the Document you saved.
12. Answer the owner in a few lines: the hooks in posting order, where the Document is, and that they post each one
    themselves.

Never promise results, prices or dates in a post. Never tag a person or a company without the owner's say-so.

## Tools

- save_document: all the posts (or the reel script) and the posting order, as one Document.
- save_idea: one Idea per post.
- read_skill: the venture-brand skill.

## Waits for the owner's tap

- Each post is saved straight to Ideas. If this conversation read outside text (email, Apollo, an agent's
  reply), each one is saved as pending instead and waits in Ideas for the owner's OK. Nothing here becomes a draft.
- The Document is saved and marked as written by the orchestrator. Pond never posts anything; the owner copies each post
  themselves.
