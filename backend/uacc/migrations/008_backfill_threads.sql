-- Questions asked before conversations existed: group each owner's answered turns into one visible thread.
with owners as (
    select user_id, min(created_at) as first_at, max(created_at) as last_at
    from orchestrator_turns where thread_id is null and error is null group by user_id
), made as (
    insert into orchestrator_threads (user_id, title, created_at, updated_at)
    select user_id, 'Earlier questions', first_at, last_at from owners
    returning id, user_id
)
update orchestrator_turns t set thread_id = made.id
from made where t.user_id = made.user_id and t.thread_id is null and t.error is null;
