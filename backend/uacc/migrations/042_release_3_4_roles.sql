-- Release 3.4 Task 1 (spec 18.0): the two roles are `owner` and `member`; `member` replaces `read_only` (the planner, the webhook agent and
-- staff sign in as members). No owner changes role; any read_only user or invite becomes member. Safe to run again.
alter table users drop constraint if exists users_role_check;
update users set role = 'member' where role = 'read_only';
alter table users add constraint users_role_check check (role in ('owner', 'member'));

alter table invites drop constraint if exists invites_role_check;
update invites set role = 'member' where role = 'read_only';
alter table invites add constraint invites_role_check check (role in ('owner', 'member'));
alter table invites alter column role set default 'member';
-- Fail closed: a row inserted without a role is a member. The app always names the role (bootstrap: owner; an
-- invite: the invite's role).
alter table users alter column role set default 'member';

-- Release 3.4 Task 2 (spec 18.4): ventures per person. For a member the assigned ventures are a data boundary the
-- server enforces (scope.Viewer); for an owner the same rows are only a saved "My ventures" filter. An outside-hosted
-- account (the webhook agent's sign-in) is always a member and sees no lead, session, document or agent-written text.
alter table users add column if not exists outside_hosted boolean not null default false;
alter table users drop constraint if exists users_outside_hosted_check;
alter table users add constraint users_outside_hosted_check check (not outside_hosted or role = 'member');

create table if not exists user_ventures (
    user_id     uuid not null references users(id),
    venture_id  uuid not null references ventures(id),
    primary key (user_id, venture_id)
);

-- An invite carries the ventures and the outside-hosted flag the new person gets on accept (archived ventures are
-- dropped then).
alter table invites add column if not exists venture_ids uuid[] not null default '{}';
alter table invites add column if not exists outside_hosted boolean not null default false;

-- An owner tags a document with a venture; members read owners' trusted documents of their ventures.
alter table documents add column if not exists venture_id uuid references ventures(id);

-- A member's push for a board change in their ventures (worker.notify_members): the agent's name only.
alter table notifications drop constraint if exists notifications_kind_check;
alter table notifications add constraint notifications_kind_check
    check (kind in ('completion_reported', 'review_required', 'failure', 'send_uncertain', 'connectivity_lost',
                    'security', 'reminder', 'agent_reply', 'card', 'morning_plan', 'evening_report', 'mail_vip',
                    'weekly_review', 'board_change'));

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update, delete on user_ventures to uacc_app;
    end if;
end $$;
