-- Release 3.3 (spec 17.0): the weekly plan and the Friday scorecard.
-- Task 3: an orchestrator task records which of the app's fixed requests it carries (policy.REQUEST_KINDS; only
-- weekly_scorecard is set so far), and a weekly_scorecard task keeps its whole reply (the planner's assessment and
-- next week's plan for every venture), which result_excerpt's 1500 characters cut short.
alter table tasks
    add column request_kind text,
    add column full_reply text check (char_length(full_reply) <= 16000);

-- Task 4: the weekly plan store and the Friday review record.
-- weekly_plans: one versioned plan per owner, venture and local week (Monday). Only an approved in-app weekly_plan
-- card makes a version active (Task 5); no connector, Chat or document tool writes here. Items are
-- [{"n": 1, "text": "..."}], at most 7 (weekly.clean_items). At most one active version per owner, venture and week.
create table weekly_plans (
    id           uuid primary key default gen_random_uuid(),
    user_id      uuid not null references users(id),
    venture_id   uuid not null references ventures(id),
    week_start   date not null check (extract(isodow from week_start) = 1),
    version      int not null check (version >= 1),
    items        jsonb not null check (jsonb_typeof(items) = 'array' and jsonb_array_length(items) <= 7),
    source       text not null check (source in ('planner', 'loki', 'owner')),
    status       text not null default 'proposed' check (status in ('proposed', 'active', 'superseded')),
    proposal_id  uuid references proposals(id),
    approved_at  timestamptz,
    created_at   timestamptz not null default now(),
    unique (user_id, venture_id, week_start, version)
);
create unique index weekly_plans_one_active on weekly_plans (user_id, venture_id, week_start) where status = 'active';

-- weekly_reviews: one Friday review per owner and week: the scorecard the app counted (weekly.scorecard, no model),
-- its Documents row, the weekly_scorecard task sent to the planner, who drafted the card (the planner, or the orchestrator in its place),
-- the orchestrator's assessment turn, the weekly_plan card and the notes document.
create table weekly_reviews (
    user_id             uuid not null references users(id),
    week_start          date not null check (extract(isodow from week_start) = 1),
    thread_id           uuid references orchestrator_threads(id),
    scorecard           jsonb,
    scorecard_doc_id    uuid references documents(id),
    planner_task_id     uuid references tasks(id),
    drafted_by          text check (drafted_by in ('planner', 'loki')),
    assessment_turn_id  uuid,
    card_id             uuid references proposals(id),
    notes_doc_id        uuid references documents(id),
    created_at          timestamptz not null default now(),
    primary key (user_id, week_start)
);

do $$ begin
    if exists (select 1 from pg_roles where rolname = 'uacc_app') then
        grant select, insert, update on weekly_plans, weekly_reviews to uacc_app;
    end if;
end $$;

-- Task 5: the Weekly plan card (proposals.kind 'weekly_plan', uacc.weekly.make_card / approve_card): the planner's
-- proposed items per venture; approving it makes the card's weekly_plans rows active. It sends nothing.
alter table proposals drop constraint proposals_kind_check;
alter table proposals add constraint proposals_kind_check
    check (kind in ('agent_message', 'email_send', 'playbook', 'morning_plan', 'reminder', 'weekly_plan'));

-- Task 6: the Friday 17:00 weekly review run (weekly.WeeklyReview, scheduler.weekly). Settings -> Automations can
-- pause it, and it notifies with its own kind. planner_sent_at: when the run sent planner_task_id (by the run's clock;
-- a resumed run waits only for what is left of the 30 minutes). planned_at: next week's plan step is done (a card
-- was made, or none because every proposed item became its own card): a retry or a recovery never makes those cards
-- again.
alter table automations drop constraint automations_name_check;
alter table automations add constraint automations_name_check
    check (name in ('morning_plan', 'evening_report', 'weekly_review'));
alter table notifications drop constraint notifications_kind_check;
alter table notifications add constraint notifications_kind_check
    check (kind in ('completion_reported', 'review_required', 'failure', 'send_uncertain', 'connectivity_lost',
                    'security', 'reminder', 'agent_reply', 'card', 'morning_plan', 'evening_report', 'mail_vip',
                    'weekly_review'));
alter table weekly_reviews add column planner_sent_at timestamptz, add column planned_at timestamptz;
