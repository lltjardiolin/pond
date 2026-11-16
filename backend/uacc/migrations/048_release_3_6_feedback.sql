-- Release 3.6 Task 5: the owner's thumbs up/down on an orchestrator answer, with an optional note (PUT
-- /orchestrator/turns/{turn_id}/feedback). One rating per turn (the turn's owner). It is for review in Settings only:
-- no prompt, history, memory or evidence path reads it. The Apollo purge nulls the note of a purged turn and keeps the
-- rating.
create table orchestrator_feedback (
    turn_id uuid primary key references orchestrator_turns(id) on delete cascade,
    user_id uuid not null references users(id),
    rating smallint not null check (rating in (-1, 1)),
    note text check (char_length(note) <= 500),
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create index orchestrator_feedback_user_created on orchestrator_feedback (user_id, created_at desc);
grant select, insert, update, delete on orchestrator_feedback to uacc_app;
