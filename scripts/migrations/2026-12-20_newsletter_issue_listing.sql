-- Which links of a newsletter email the bot scored, and which its
-- below-threshold list already showed.
--
-- A digest lists each below-threshold link once, on the run that scored it.
-- If the process stopped after saving the scores but before the list went
-- out, the retry saw those links as already known and acknowledged the
-- email without ever listing them. Now the email's record names the links
-- it scored (saved before the scores) and the ones listed (saved after the
-- list arrives), so a retry lists exactly what is missing.
--
-- Run BEFORE deploying the version that uses it: without the columns every
-- digest with new links fails to save, and its email stays unseen (retried
-- each run) until they exist. Idempotent.

ALTER TABLE public.newsletter_issues
    ADD COLUMN IF NOT EXISTS scored_ids JSONB NOT NULL DEFAULT '[]',
    ADD COLUMN IF NOT EXISTS listed_ids JSONB NOT NULL DEFAULT '[]';
