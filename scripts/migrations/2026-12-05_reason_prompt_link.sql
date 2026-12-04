-- Reason prompts survive restarts by exact vote row.
--
-- The bot records each vote's reason prompt (chat id + message id: Telegram
-- message ids are only unique within a chat) on the vote row, once both
-- exist. After a restart, ✅ / ✏️ / a typed reply on that prompt look the
-- row up here and write the reason to exactly it. Prompts sent before this
-- existed fall back to matching the latest vote. Idempotent.

ALTER TABLE public.signals ADD COLUMN IF NOT EXISTS prompt_chat_id BIGINT;
ALTER TABLE public.signals ADD COLUMN IF NOT EXISTS prompt_message_id BIGINT;
DROP INDEX IF EXISTS public.idx_signals_prompt;
CREATE INDEX IF NOT EXISTS idx_signals_prompt
    ON public.signals(prompt_chat_id, prompt_message_id) WHERE prompt_message_id IS NOT NULL;
