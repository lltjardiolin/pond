-- The person a Pond install belongs to is the Chat role 'owner' on every install. Installs made before this
-- migration named that role after the owner; their rows and constraint move to 'owner' here (fresh installs already
-- have it from 024/035, so this changes nothing there).
alter table chat_messages drop constraint chat_messages_role_check;
update chat_messages set role = 'owner' where role not in ('owner', 'claude', 'chatgpt', 'agent', 'loki');
alter table chat_messages add constraint chat_messages_role_check
    check (role in ('owner', 'claude', 'chatgpt', 'agent', 'loki'));
drop index if exists chat_messages_replies;
create index chat_messages_replies on chat_messages (created_at) where role <> 'owner';
