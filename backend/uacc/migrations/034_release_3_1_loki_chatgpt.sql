-- Release 3.1 Task 7 (spec 15.5): ChatGPT as the orchestrator's engine. The provider row holds no key and no token: the sign-in
-- lives in the owner's private Codex home (codex_engine.home).
alter table llm_providers drop constraint llm_providers_kind_check;
alter table llm_providers add constraint llm_providers_kind_check
    check (kind in ('claude_subscription', 'chatgpt_subscription', 'anthropic', 'openai', 'xai', 'minimax', 'gemini',
                    'ollama'));
-- engine_notice: set when the turn ran on another engine than the one the owner chose (ChatGPT unavailable: flag off,
-- Codex version changed, safety check not passed), shown with the turn in the thread.
alter table orchestrator_turns add column engine_notice text check (length(engine_notice) <= 500);
