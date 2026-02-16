-- =========================================================================================================
-- POSTGRESQL CAMPAIGN NOTIFICATION TRIGGER (Alternative Script)
-- Purpose: This script sets up a PostgreSQL trigger to notify the application whenever a campaign is updated.
-- Usage: Execute this script in your PostgreSQL database SQL editor (e.g., DBeaver, pgAdmin).
-- =========================================================================================================

-- 1. Create the Notification Function
-- This function sends a notification to the 'campaign_updates' channel.
CREATE OR REPLACE FUNCTION notify_campaign_change() RETURNS trigger AS $$
BEGIN
  -- Notify the channel with the Campaign ID
  PERFORM pg_notify('campaign_updates', NEW.id::text);
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

-- 2. Cleanup (Optional)
-- Drop the trigger if it already exists to avoid errors
DROP TRIGGER IF EXISTS campaign_status_trigger ON campaigns;

-- 3. Attach Trigger to Campaigns Table
-- This trigger fires AFTER an UPDATE on the campaigns table.
CREATE TRIGGER campaign_status_trigger
AFTER UPDATE ON campaigns
FOR EACH ROW
EXECUTE FUNCTION notify_campaign_change();

-- =========================================================================================================
-- VERIFICATION STEPS:
-- 1. After running, check the 'Triggers' folder under the 'campaigns' table in your database explorer.
-- 2. You should see 'campaign_status_trigger' listed.
-- =========================================================================================================