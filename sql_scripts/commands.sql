-- =========================================================================================================
-- DATABASE NOTIFICATION TRIGGERS
-- Purpose: This script sets up a PostgreSQL trigger to notify the application whenever a campaign is updated.
-- This allows the application (e.g., campaign worker) to react immediately to changes (start/stop/modify).
-- =========================================================================================================

-- 0. Cleanup (Optional)
-- Run this line manually if you need to redefine the trigger due to errors.
-- DROP TRIGGER IF EXISTS campaign_status_trigger ON campaigns;


-- 1. Create Notification Function
-- This function executes whenever a row in the 'campaigns' table is inserted, updated, or deleted.
-- It sends a notification to the 'campaign_updates' channel with the Campaign ID.
CREATE OR REPLACE FUNCTION notify_campaign_change() RETURNS trigger AS $$
BEGIN
  IF (TG_OP = 'DELETE') THEN
    -- If deleted, send the OLD ID so we can stop processing it.
    PERFORM pg_notify('campaign_updates', OLD.id::text);
    RETURN OLD;
  ELSE
    -- If inserted or updated, send the NEW ID so we can refresh/start it.
    PERFORM pg_notify('campaign_updates', NEW.id::text);
    RETURN NEW;
  END IF;
END;
$$ LANGUAGE plpgsql;


-- 2. Attach Trigger to Table
-- This attaches the function above to the 'campaigns' table.
-- It will fire AFTER any change (INSERT, UPDATE, DELETE).
CREATE TRIGGER campaign_status_trigger
AFTER INSERT OR UPDATE OR DELETE ON campaigns
FOR EACH ROW
EXECUTE FUNCTION notify_campaign_change();