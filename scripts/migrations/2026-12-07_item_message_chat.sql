-- Which chat an item's telegram_message_id belongs to.
--
-- Telegram message ids are only unique within a chat. When the bot moved to
-- a new chat (2026-10-23) its ids restarted at 1, so a reply or reaction in
-- the new chat could be matched to an item sent months ago in the old one.
-- Lookups now require the chat as well. Idempotent.
--
-- Run before deploying the version that uses it: the bot writes this column
-- when it marks an item as sent.

ALTER TABLE public.items ADD COLUMN IF NOT EXISTS telegram_chat_id BIGINT;

-- Items sent since the move are in the chat the reason prompts are linked to
-- (2026-12-05_reason_prompt_link.sql). Older ones stay NULL: unreachable.
-- If your chat never changed, lower the date to cover all your items.
UPDATE public.items
SET telegram_chat_id = (
    SELECT prompt_chat_id FROM public.signals
    WHERE prompt_chat_id IS NOT NULL
    ORDER BY id DESC LIMIT 1
)
WHERE telegram_chat_id IS NULL
  AND telegram_message_id IS NOT NULL
  AND sent_to_telegram >= '2026-10-23 00:00:00+00';
