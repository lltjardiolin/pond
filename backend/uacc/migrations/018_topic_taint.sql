-- Release 1.1: a topic the orchestrator filed while its turn had read untrusted text is itself agent-influenced. The flag makes a
-- later turn in that conversation start tainted ("filing") and list_channels wrap the topic as untrusted. The
-- owner moving the conversation clears it.
alter table orchestrator_threads add column topic_tainted boolean not null default false;
