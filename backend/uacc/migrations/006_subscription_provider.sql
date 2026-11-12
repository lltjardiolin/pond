-- Orchestrator can run on the owner's Claude subscription through the official Claude Code CLI (no API key).
alter table llm_providers drop constraint llm_providers_kind_check;
alter table llm_providers add constraint llm_providers_kind_check
    check (kind in ('claude_subscription', 'anthropic', 'openai', 'xai', 'minimax', 'gemini', 'ollama'));
