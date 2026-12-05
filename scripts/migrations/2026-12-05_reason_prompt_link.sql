-- Reason prompts survive restarts by exact vote row.
--
-- The bot records each vote's reason prompt (chat id + message id: Telegram
-- message ids are only unique within a chat) on the vote row, once both
-- exist. After a restart, ✅ / ✏️ / a typed reply on that prompt look the
-- row up here and write the reason to exactly it. Prompts sent before this
-- existed fall back to matching the latest vote. Idempotent.
--
-- Run before deploying the version that uses it (the bot calls the RPC below).

ALTER TABLE public.signals ADD COLUMN IF NOT EXISTS prompt_chat_id BIGINT;
ALTER TABLE public.signals ADD COLUMN IF NOT EXISTS prompt_message_id BIGINT;
DROP INDEX IF EXISTS public.idx_signals_prompt;
CREATE INDEX IF NOT EXISTS idx_signals_prompt
    ON public.signals(prompt_chat_id, prompt_message_id) WHERE prompt_message_id IS NOT NULL;

-- Reason for a recovered prompt: one conditional UPDATE, so the "still the
-- item's latest vote" check and the write can't be split by a newer vote
-- (deterministic latest: created_at, then id). Zero rows → stale prompt.
-- Server-only: callable by service_role alone.
CREATE OR REPLACE FUNCTION public.set_vote_reason_if_latest(
    p_signal_id bigint, p_item_id text, p_reason text
)
RETURNS boolean
LANGUAGE sql
AS $$
    WITH updated AS (
        UPDATE public.signals s
        SET reason = p_reason
        WHERE s.id = p_signal_id
          AND s.kind = 'vote'
          AND s.item_id = p_item_id
          AND s.id = (
              SELECT l.id FROM public.signals l
              WHERE l.item_id = p_item_id AND l.kind = 'vote'
              ORDER BY l.created_at DESC, l.id DESC
              LIMIT 1
          )
        RETURNING s.id
    )
    SELECT EXISTS (SELECT 1 FROM updated);
$$;
REVOKE EXECUTE ON FUNCTION public.set_vote_reason_if_latest(bigint, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.set_vote_reason_if_latest(bigint, text, text) TO service_role;
