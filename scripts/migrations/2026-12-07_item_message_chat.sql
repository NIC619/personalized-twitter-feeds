-- Which chat an item's telegram_message_id belongs to.
--
-- Telegram message ids are only unique within a chat. When the bot moved to
-- a new chat its ids restarted at 1, so a reply or reaction in the new chat
-- could be matched to an item sent months ago in the old one. Lookups now
-- require the chat as well.
--
-- Run before deploying the version that uses it (the bot writes this column
-- when it marks an item as sent), and once more after: items sent by the old
-- version in between have no chat yet. Idempotent.

-- One block, so a failed check also undoes the new column.
DO $$
DECLARE
    -- First delivery to the current chat: 2026-10-23 06:27:33 UTC (message 3).
    -- The last one to the old chat was on 2026-10-22. Change this for another
    -- deployment; use '-infinity' if the chat never changed.
    moved_at TIMESTAMPTZ := '2026-10-23 06:27:00+00';
    -- NULL: the one chat the reason prompts are linked to
    -- (2026-12-05_reason_prompt_link.sql). Set your TELEGRAM_CHAT_ID here if
    -- the check below stops the script.
    chat BIGINT := NULL;
    chats INTEGER;
BEGIN
    ALTER TABLE public.items ADD COLUMN IF NOT EXISTS telegram_chat_id BIGINT;

    IF chat IS NULL THEN
        SELECT count(DISTINCT prompt_chat_id), min(prompt_chat_id) INTO chats, chat
        FROM public.signals WHERE prompt_chat_id IS NOT NULL;
        IF chats <> 1 THEN
            RAISE EXCEPTION 'Reason prompts name % chats, expected 1: set "chat" in this script', chats;
        END IF;
    END IF;

    -- Items without a chat that were sent since the move, plus those already
    -- assigned to it, must not share a message id.
    IF EXISTS (
        SELECT 1 FROM public.items
        WHERE telegram_message_id IS NOT NULL
          AND (telegram_chat_id = chat
               OR (telegram_chat_id IS NULL AND sent_to_telegram >= moved_at))
        GROUP BY telegram_message_id HAVING count(*) > 1
    ) THEN
        RAISE EXCEPTION 'Duplicate message ids since %: "moved_at" is too early', moved_at;
    END IF;

    UPDATE public.items SET telegram_chat_id = chat
    WHERE telegram_chat_id IS NULL
      AND telegram_message_id IS NOT NULL
      AND sent_to_telegram >= moved_at;
END $$;

-- Expect one row per chat; NULL is the old chat.
SELECT telegram_chat_id, count(*) AS items, min(sent_to_telegram), max(sent_to_telegram)
FROM public.items WHERE telegram_message_id IS NOT NULL
GROUP BY telegram_chat_id;
