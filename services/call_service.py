import json
import logging
import random
import threading
import asyncio
from datetime import datetime
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from config import Config
from models import (
    CallLog, CallStatus, CallDirection, TwilioConfig, 
    Agent, Contact, Campaign, AgentDocument, User
)
from database import get_db_session
from plugins.zoho import ZohoPlugin

from livekit import api
from livekit.protocol.sip import CreateSIPParticipantRequest
from livekit import api as lk_api_structs

logger = logging.getLogger(__name__)

class CallService:
    """
    Service class responsible for initiating outbound calls via LiveKit SIP trunk.
    Handles database logging, Zoho CRM integration (lead creation), metadata construction,
    and asynchronous dispatching of calls.
    """
    
    @staticmethod
    def initiate_call(
        db: Session,
        agent: Agent,
        contact: Contact,
        campaign: Campaign = None,
        transfer_to: str = None,
        is_test_call: bool = False
    ) -> dict:
        """
        Initiate a call to a contact using the specified agent configuration.
        
        This method performs the following steps:
        1. Validates telephony configuration (Twilio SIP Trunk).
        2. Creates a CallLog entry in the database.
        3. Integrates with Zoho CRM to create a lead if enabled.
        4. Constructs comprehensive metadata (Agent prompt, RAG instructions, Plugin config).
        5. Dispatches the call asynchronously via LiveKit API.
        
        Args:
            db (Session): Database session.
            agent (Agent): The AI Agent instance making the call.
            contact (Contact): The recipient contact details.
            campaign (Campaign, optional): The associated campaign. Defaults to None.
            transfer_to (str, optional): Phone number to transfer to if requested. Defaults to None.
            is_test_call (bool, optional): Flag indicating if this is a test call. Defaults to False.

        Returns:
            dict: Dictionary containing call_id, room_name, status message, and metadata.
            
        Raises:
            ValueError: If the user lacks a valid telephony configuration.
        """
        
        # 1. Validate Telephony Configuration
        twilio_config = db.query(TwilioConfig).filter_by(user_id=agent.user_id).first()
        if not twilio_config or not twilio_config.livekit_trunk_id:
            raise ValueError("Telephony not configured for this user")
            
        # 2. Create Call Log Entry (Database)
        call_log = CallLog(
            agent_id=agent.id,
            contact_id=contact.id if contact else None,
            campaign_id=campaign.id if campaign else None,
            direction=CallDirection.OUTBOUND,
            status=CallStatus.IN_PROGRESS,
            cost=0.0 # Will be updated after call completion
        )
        db.add(call_log)
        db.commit()
        db.refresh(call_log)

        # --- ZOHO INTEGRATION: Create Lead on Call Start ---
        try:
            plugin_config = agent.plugin_config or {}
            zoho_config = plugin_config.get("zoho_crm", {})
            
            if zoho_config.get("enabled"):
                # Check user connection status
                user = agent.user
                user_zoho_conf = user.config.get("zoho_crm", {}) if user.config else {}
                
                if user_zoho_conf.get("client_id") and user_zoho_conf.get("status") == "connected":
                    
                    # Prepare Lead Data from Contact
                    lead_data = {
                        "Last_Name": contact.name or "Unknown",
                        "Phone": contact.phone,
                        "Email": contact.email,
                        "Company": contact.company,
                        "Description": f"Outbound Call Initiated.\nAgent Id: {agent.id}\nAgent Name: {agent.name}",
                        "agent_id": agent.id,
                        "agent_name": agent.name
                    }
                    
                    # Create Lead (Fire and Forget - log error but don't stop call)
                    print(f"ℹ️ Creating Zoho Lead for {contact.phone}...")
                    try:
                        zoho_result = ZohoPlugin.create_lead(user_zoho_conf, lead_data)
                        if zoho_result.get("updated_config"):
                             # Update User Config if token refreshed during lead creation
                             user_config = user.config
                             user_config["zoho_crm"] = zoho_result["updated_config"]
                             user.config = user_config
                             flag_modified(user, "config")
                             db.commit()
                        print(f"✅ Zoho Lead Created: {zoho_result.get('zoho_id')}")
                    except Exception as z_err:
                        print(f"⚠️ Failed to create Zoho Lead: {z_err}")
                        # Don't fail the call if Zoho fails
        except Exception as e:
            print(f"⚠️ Zoho Integration Error: {e}")
        # ----------------------------------------------------
        
        # 3. Build Metadata
        # This metadata is passed to the agent.py worker via LiveKit
        
        # --- RAG PROMPT LOGIC ---
        final_system_prompt = agent.system_prompt
        if agent.rag_tool:
            rag_instructions = (
                "\n\n"
                "## KNOWLEDGE BASE ACCESS (SMART AUTOMATION)\n"
                "You have access to a specific Knowledge Base to answer complex or specific user questions.\n"
                "\n"
                "### ⚠️ WHEN TO SEARCH (Fall-back only):\n"
                "1. **Primary Source:** ALWAYS use your 'System Prompt' and 'Context' first.\n"
                "2. **Secondary Source:** ONLY use 'search_knowledge_base' if the user asks for info NOT in your instructions.\n"
                "\n"
                "### ⛔ DO NOT SEARCH IF:\n"
                "- The answer is already in your persona/script.\n"
                "- The user asks about your name, role, or basic qualification questions.\n"
                "- The user engages in small talk.\n"
                "\n"
                "### 🚦 EXECUTION RULE:\n"
                "- **IF** the question is OUTSIDE your script/knowledge -> **IMMEDIATELY** call the tool.\n"
                "- **ELSE** -> Answer directly from your instructions.\n"
                "\n"
                "## SEARCHING BEHAVIOR\n"
                "If you decide to search:\n"
                "1. Use a filler phrase NATURALLY: 'That's a good question, let me double-check...', 'Hang on, let me look that up...'\n"
                "2. Trigger the tool and wait for the result.\n"
            )
            final_system_prompt += rag_instructions
            
            doc = db.query(AgentDocument).filter_by(agent_id=agent.id).first()
            if doc and doc.description:
                rag_desc = doc.description

            if rag_desc:
                final_system_prompt += f"\n\n## KNOWLEDGE BASE INSTRUCTIONS\n{rag_desc}"
        else:
            # Correctly placed ELSE block for rag_tool=False (Restriction Logic)
            print(f"ℹ️ RAG Displayed for Agent {agent.name}. Appending restrictions...")
            restriction_instructions = (
                "\n\n"
                "## TOOL ACCESS RESTRICTION (CRITICAL)\n"
                "You DO NOT have access to any knowledge base or internal documents. "
                "You are STRICTLY FORBIDDEN from using the 'query_knowledge_base' tool. "
                "If asked for documents, you must state you do not have access."
            )
            final_system_prompt += restriction_instructions
        # ------------------------
        
        # --- PREPARE PLUGIN CONFIG (Inheritance Logic) ---
        final_plugin_config = agent.plugin_config or {}
        
        # 1. Resolve Google Calendar Credentials
        # If agent config doesn't have VALID credentials (refresh_token), check User config
        agent_google = final_plugin_config.get("google", {})
        is_agent_google_enabled = agent_google.get("enabled", False) # Default FALSE
        agent_creds = agent_google.get("credentials", {})
        has_valid_agent_creds = agent_creds and agent_creds.get("refresh_token")
        
        if is_agent_google_enabled and not has_valid_agent_creds:
            print(f"ℹ️ [CallService] Agent {agent.name} lacks valid credentials. checking User...")
            # Fallback to User Config
            user = db.query(User).filter_by(id=agent.user_id).first()
            if user and user.config and "google" in user.config:
                 user_google = user.config["google"]
                 # Only inherit if user has credentials
                 if user_google.get("credentials"):
                     # Merge: Use User creds but keep Agent specific settings if any
                     contact_plugin_config = final_plugin_config.copy()
                     if "google" not in contact_plugin_config:
                         contact_plugin_config["google"] = {}
                         
                     contact_plugin_config["google"]["credentials"] = user_google["credentials"]
                     # Inherit working hours (Support 'availability' OR 'working_hours')
                     if "working_hours" not in contact_plugin_config["google"]:
                         if "availability" in user_google:
                             contact_plugin_config["google"]["working_hours"] = user_google["availability"]
                         elif "working_hours" in user_google:
                             contact_plugin_config["google"]["working_hours"] = user_google["working_hours"]
                         
                     final_plugin_config = contact_plugin_config
                     print(f"ℹ️ [CallService] Inherited Google Credentials from User for Agent {agent.name}")
                 else:
                     print(f"⚠️ [CallService] User found but credentials missing in 'google' config: {user_google.keys()}")
            else:
                 print(f"⚠️ [CallService] User config missing or no 'google' key for user_id: {agent.user_id}")
        else:
             print(f"ℹ️ [CallService] Agent has its own Google credentials")

        print(f"DEBUG: Final Plugin Config Keys: {final_plugin_config.keys()}")
        if 'google' in final_plugin_config:
             print(f"DEBUG: Google Config Keys: {final_plugin_config['google'].keys()}")

        metadata = {
            "agent": {
                "id": agent.id,
                "name": agent.name,
                "system_prompt": final_system_prompt,
                "voice_id": agent.voice_id,
                "voice_gender": agent.voice_gender,
                "model": "gpt-realtime-mini",
                "type": agent.type,
                "user_id": agent.user_id,
                "rag_tool": agent.rag_tool if agent else False,
                "plugin_config": final_plugin_config
            },
            "contact": {
                "id": contact.id if contact else "test-contact",
                "name": contact.name if contact else "Test User",
                "phone": contact.phone if contact else "0000000000",
                "email": contact.email if contact else "",
                "company": contact.company if contact else "",
                **(contact.custom_fields if contact and contact.custom_fields else {})
            },
            "campaign": {
                "id": campaign.id if campaign else None,
                "name": campaign.name if campaign else None,
                "max_retries": campaign.max_retries if campaign else 3
            } if campaign else {},
            "dial_info": {
                "phone_number": contact.phone if contact else "0000000000",
                "transfer_to": transfer_to
            },
            "call_id": call_log.id,
            "is_test_call": is_test_call
        }
        
        # 4. Generate Room Name
        # We use a deterministic room name so we can close it later if needed (e.g., pause campaign)
        room_name = f"call-{call_log.id}"
        
        # 5. Initiate LiveKit Call (Async Background Task)
        # We start this in a thread so the request returns immediately
        phone_number = contact.phone if contact else "0000000000"
        
        thread = threading.Thread(
            target=CallService._dispatch_to_livekit,
            args=(
                twilio_config.livekit_trunk_id,
                phone_number,
                room_name,
                metadata,
                call_log.id
            )
        )
        thread.daemon = True
        thread.start()
        
        return {
            "call_id": call_log.id,
            "room_name": room_name,
            "message": "Call dispatched successfully",
            "metadata": metadata
        }

    @staticmethod
    def _dispatch_to_livekit(trunk_id, phone_number, room_name, metadata, call_log_id):
        """
        Internal method to execute the LiveKit API call in a separate thread.
        
        Args:
            trunk_id (str): LiveKit SIP Trunk ID.
            phone_number (str): The recipient's phone number.
            room_name (str): Unique name for the LiveKit room.
            metadata (dict): Metadata to be passed to the agent session.
            call_log_id (str): ID of the CallLog record to update in case of failure.
        """
        
        async def _call():
            try:
                livekit_api = api.LiveKitAPI(
                    url=Config.LIVEKIT_URL,
                    api_key=Config.LIVEKIT_API_KEY,
                    api_secret=Config.LIVEKIT_API_SECRET
                )
                
                request = CreateSIPParticipantRequest(
                    sip_trunk_id=trunk_id,
                    sip_call_to=phone_number,
                    room_name=room_name,
                    participant_identity=f"caller-{call_log_id}",
                    participant_name="AI Agent",
                    participant_metadata=json.dumps(metadata),
                    krisp_enabled=True,
                    # Don't wait for answer here, let the agent handle the connected state.
                    # This prevents "Timeout" errors causing False Failures in DB.
                    wait_until_answered=False 
                )
                
                # Create dispatch request to trigger the agent with metadata
                print(f"[CallService] 🤖 Dispatching agent to room: {room_name}...")
                
                dispatch = await livekit_api.agent_dispatch.create_dispatch(
                    lk_api_structs.CreateAgentDispatchRequest(
                        room=room_name,
                        agent_name=Config.LIVEKIT_AGENT_NAME,  # Dynamic agent name from config
                        metadata=json.dumps(metadata)
                    )
                )
                print(f"[CallService] ✅ Agent Dispatched! ID: {dispatch.id}")

                print(f"[CallService] Dialing {phone_number} on trunk {trunk_id}...")
                participant = await livekit_api.sip.create_sip_participant(request)
                
                print(f"[CallService] Connected: {participant.sip_call_id}")
                
                # Update status to COMPLETED (or In Progress confirmed)
                # Note: Real status updates should come from Webhooks, but this confirms dispatch success
                pass
                
                await livekit_api.aclose()
                
            except Exception as e:
                print(f"[CallService] Call Failed: {e}")
                
                # Update DB to failed
                db = get_db_session()
                try:
                    log = db.query(CallLog).filter_by(id=call_log_id).first()
                    if log:
                        log.status = CallStatus.FAILED
                        db.commit()
                finally:
                    db.close()

        asyncio.run(_call())
