-- Release 3.7 Task 2 (spec Part 1): an agent may be in several ventures, so each new task carries the venture it is
-- for (null = Shared: none chosen, or from before 3.7). A card carries the venture it will give its task, and a Chat
-- conversation can be set to one (its tags use it for an agent in that venture).
alter table tasks add column venture_id uuid null references ventures(id);
alter table proposals add column venture_id uuid null references ventures(id);
alter table chat_conversations add column venture_id uuid null references ventures(id);
create index tasks_venture on tasks (venture_id) where venture_id is not null;

-- Call 6 ("old tasks never move"): every existing task of an agent that is in exactly one active venture gets that
-- venture, so past work stays where the scorecard counted it.
update tasks t set venture_id = v.id
from ventures v
where v.archived_at is null
  and t.venture_id is null
  and t.integration_id || ':' || t.profile_key = any(v.agent_keys)
  and (select count(*) from ventures w
       where w.archived_at is null and t.integration_id || ':' || t.profile_key = any(w.agent_keys)) = 1;
