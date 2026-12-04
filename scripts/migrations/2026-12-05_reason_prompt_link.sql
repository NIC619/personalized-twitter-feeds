-- Reason prompts survive restarts by exact vote row.
--
-- The bot records the Telegram message id of each vote's reason prompt on
-- the vote row, once both exist. After a restart, ✅ / ✏️ / a typed reply on
-- that prompt look the row up here and write the reason to exactly it.
-- Prompts sent before this column existed fall back to matching the
-- latest vote (value, strength, voted message). Idempotent.

ALTER TABLE public.signals ADD COLUMN IF NOT EXISTS prompt_message_id BIGINT;
CREATE INDEX IF NOT EXISTS idx_signals_prompt
    ON public.signals(prompt_message_id) WHERE prompt_message_id IS NOT NULL;
