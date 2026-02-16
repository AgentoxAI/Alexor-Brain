import time
import logging
import sys
import os
import asyncio
import select
import psycopg2
from datetime import datetime, timedelta

# SQLAlchemy Imports
from sqlalchemy.orm import Session
from sqlalchemy import func

# Ensure we can import from current directory
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

# Local Imports
from database import get_db_session
from config import Config
from models import (
    Campaign, CampaignStatus, User, Contact, 
    CallLog, CallStatus, Agent
)
from services.call_service import CallService
from livekit import api

# Configure Logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("campaign_worker")

class CampaignManager:
    """
    Manages the execution of automated calling campaigns.
    
    Responsibilities:
    1.  Listens for database notification triggers (campaign updates).
    2.  Activates scheduled campaigns.
    3.  Selects eligible contacts based on rules (concurrency, retries, cooldowns).
    4.  Dispatches calls via CallService.
    5.  Handles campaign pauses/stops by terminating active calls.
    """
    
    def __init__(self):
        self.running = True

    def _connect_db(self):
        """Helper to establish a persistent connection to the database for LISTEN/NOTIFY."""
        while True:
            try:
                print("🔄 Connecting to Database...")
                conn = psycopg2.connect(Config.SQLALCHEMY_DATABASE_URI)
                conn.set_isolation_level(psycopg2.extensions.ISOLATION_LEVEL_AUTOCOMMIT)
                cursor = conn.cursor()
                cursor.execute("LISTEN campaign_updates;")
                print("✅ Connected to Database (listening for 'campaign_updates')")
                return conn
            except Exception as e:
                print(f"❌ DB Connection Failed: {e}. Retrying in 5s...")
                time.sleep(5)

    def run(self):
        """Main worker loop that listens for signals and processes campaigns."""
        print("Campaign Worker Started with Neon LISTEN mode")
        
        # Initial Connection
        conn = self._connect_db()

        while self.running:
            try:
                # select.select waits for database signal (180 seconds timeout)
                # This saves CPU and I/O compared to polling
                if select.select([conn], [], [], 180) == ([], [], []):
                    # Timeout: If no signal received, run routine check anyway
                    self.process_campaigns()
                else:
                    conn.poll()
                    while conn.notifies:
                        notify = conn.notifies.pop(0)
                        print(f"🚀 Neon Signal Received: Campaign {notify.payload} updated!")
                        self.process_campaigns()

            except psycopg2.OperationalError as e:
                print(f"⚠️ DB Connection Lost: {e}. Reconnecting...")
                conn = self._connect_db()
                
            except Exception as e:
                print(f"❌ Unexpected Error in Worker Loop: {e}")
                time.sleep(5) # Prevent tight loop on unexpected crashes


    def process_campaigns(self):
        """Orchestrates the campaign processing logic."""
        db = get_db_session()
        try:
            # 1. Activate Pending Campaigns that are due
            self._activate_scheduled_campaigns(db)
            
            # 2. Process In-Progress Campaigns
            campaigns = db.query(Campaign).filter(
                Campaign.status == CampaignStatus.IN_PROGRESS
            ).all()

            # Force refresh session to ensure we see latest CallLogs from verify threads
            db.expire_all()
            
            for campaign in campaigns:
                print(f"Processing Campaign: {campaign.name} ({campaign.id})")
                self._process_single_campaign(db, campaign)
                
            # 3. Handle Paused/Stopped Campaigns (Stop active calls)
            self._cleanup_paused_campaigns(db)

        finally:
            db.close()

    def _activate_scheduled_campaigns(self, db: Session):
        """Move PENDING campaigns to IN_PROGRESS if time has arrived"""
        now = datetime.utcnow()
        
        # Find Pending campaigns where schedule_time <= now OR schedule_time is None (immediate)
        # Assuming 'DRAFT' is default and user sets to 'PENDING/DRAFT' to start.
        # We look for DRAFT status here based on current usage.
        
        pending_campaigns = db.query(Campaign).filter(
            Campaign.status == CampaignStatus.DRAFT, 
            (Campaign.schedule_time <= now) | (Campaign.schedule_time == None)
        ).all()
        
        for camp in pending_campaigns:
            print(f"Starting scheduled campaign: {camp.name} ({camp.id})")
            camp.status = CampaignStatus.IN_PROGRESS
            db.commit()

    def _process_single_campaign(self, db: Session, campaign: Campaign):
        """Core logic for a single running campaign: Select contact and dispatch call."""
        user = db.query(User).filter_by(id=campaign.user_id).first()
        if not user:
            print(f"User {campaign.user_id} not found for campaign {campaign.id}")
            return

        # --- A. Balance Check ---
        MIN_BALANCE = Config.MINIMUM_CALL_BALANCE
        if (user.credits_balance or 0.0) < MIN_BALANCE:
            print(f"Insufficient balance for user {user.id}. Pausing campaign {campaign.id}.")
            campaign.status = CampaignStatus.FAILED
            # Ideally log a reason if schema supports it
            db.commit()
            return

        # --- B. Concurrency Check ---
        active_calls_count = db.query(CallLog).filter(
            CallLog.campaign_id == campaign.id,
            CallLog.status == CallStatus.IN_PROGRESS
        ).count()
        
        if active_calls_count >= campaign.max_concurrent_calls:
            # Max concurrency reached, wait for calls to finish
            return

        # --- C. Select Next Contact ---
        # Find a contact that is eligible:
        # 1. Has NOT completed the call successfully.
        # 2. Has NOT exceeded max_retries.
        # 3. Is NOT currently in progress.
        # 4. Has waited the cool-down period since last attempt (if applicable).

        # Define the cool-down period
        cooldown_threshold = datetime.now() - timedelta(minutes=Config.COOLDOWN_MINUTES)

        # Subquery A: Contacts who have COMPLETED the campaign
        completed_subquery = db.query(CallLog.contact_id).filter(
            CallLog.campaign_id == campaign.id,
            CallLog.status == CallStatus.COMPLETED
        ).scalar_subquery()

        # Subquery B: Contacts who have EXHAUSTED their retries
        max_retries = campaign.max_retries or 3
        exhausted_subquery = db.query(CallLog.contact_id).filter(
            CallLog.campaign_id == campaign.id
        ).group_by(CallLog.contact_id).having(
            func.count(CallLog.id) >= max_retries
        ).scalar_subquery()
        
        # Subquery C: Contacts who are CURRENTLY IN PROGRESS
        in_progress_subquery = db.query(CallLog.contact_id).filter(
            CallLog.campaign_id == campaign.id,
            CallLog.status == CallStatus.IN_PROGRESS
        ).scalar_subquery()

        # Subquery D: Contacts called RECENTLY (within cooldown)
        recent_calls_subquery = db.query(CallLog.contact_id).filter(
            CallLog.campaign_id == campaign.id,
            CallLog.created_at >= cooldown_threshold 
        ).scalar_subquery()
        
        # Select contact NOT in A, B, C, or D
        next_contact = db.query(Contact).filter(
            Contact.list_id == campaign.contact_list_id,
            ~Contact.id.in_(completed_subquery),
            ~Contact.id.in_(exhausted_subquery),
            ~Contact.id.in_(in_progress_subquery),
            ~Contact.id.in_(recent_calls_subquery)
        ).first()

        if not next_contact:
            # No more eligible contacts.
            # If no calls are active, mark campaign as COMPLETED.
            if active_calls_count == 0:
                print(f"Campaign {campaign.name} ({campaign.id}) Completed.")
                campaign.status = CampaignStatus.COMPLETED
                db.commit()
            return
            
        # --- D. Dispatch Call ---
        # Double check balance before this specific call (redundant but safe)
        if (user.credits_balance or 0.0) < MIN_BALANCE:
             campaign.status = CampaignStatus.FAILED
             db.commit()
             return

        agent = db.query(Agent).filter_by(id=campaign.agent_id).first()
        if not agent:
             print(f"Agent {campaign.agent_id} not found")
             return

        try:
            print(f"Dispatching call to {next_contact.phone} for campaign {campaign.name}")
            CallService.initiate_call(
                db=db,
                agent=agent,
                contact=next_contact,
                campaign=campaign
            )
            # initiate_call creates the CallLog, so next iteration will correctly see it as 'In Progress'
        except Exception as e:
            print(f"Failed to dispatch call: {e}")
            # If dispatch fails, avoid infinite loop by potentially logging or just retrying later
            pass

    def _cleanup_paused_campaigns(self, db: Session):
        """Stop active calls for paused/failed campaigns immediately."""
        # Find active calls where the parent campaign is NOT In Progress
        active_orphaned_calls = db.query(CallLog).join(Campaign).filter(
            CallLog.status == CallStatus.IN_PROGRESS,
            Campaign.status.in_([
                CampaignStatus.PAUSED, 
                CampaignStatus.FAILED, 
                CampaignStatus.COMPLETED
            ])
        ).all()
        
        if not active_orphaned_calls:
            return
            
        # Terminate them asynchronously via LiveKit API
        try:
            # Create a new event loop specific for this sync method call if needed, 
            # but usually run is blocking so we use asyncio.run
            asyncio.run(self._terminate_calls(active_orphaned_calls))
        except Exception as e:
            print(f"Error terminating orphaned calls: {e}")
        
        # Update their status in DB
        for call in active_orphaned_calls:
            call.status = CallStatus.FAILED # Mark as FAILED (Interrupted)
        db.commit()

    async def _terminate_calls(self, calls):
         """Async helper to terminate LiveKit rooms for paused campaigns."""
         livekit_api = api.LiveKitAPI(
            url=Config.LIVEKIT_URL,
            api_key=Config.LIVEKIT_API_KEY,
            api_secret=Config.LIVEKIT_API_SECRET
         )
         
         try:
             for call in calls:
                 room_name = f"call-{call.id}"  # Must match room naming convention in CallService
                 try:
                     print(f"Terminating call {call.id} (Room: {room_name}) due to campaign pause/stop")
                     await livekit_api.room.delete_room(api.DeleteRoomRequest(room=room_name))
                 except Exception as e:
                     print(f"Failed to delete room {room_name}: {e}")
         finally:
             await livekit_api.aclose()

if __name__ == "__main__":
    manager = CampaignManager()
    manager.run()
