-- Which untrusted sources a turn's prompt or tools carried (agent-written evidence, earlier turns, tool reads). A
-- later turn in the thread replays this turn's answer, so it starts tainted when this one was. Null on rows from
-- before this column: unknown, treated as tainted.
alter table orchestrator_turns add column tainted_by text[];
