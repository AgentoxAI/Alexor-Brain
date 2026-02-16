import logging
import re
import subprocess
import secrets
import random
import os
import json
import asyncio
import traceback
from datetime import datetime

from twilio.base.exceptions import TwilioRestException
from twilio.rest import Client
from database import get_db_session
from models import TwilioConfig
from livekit import api

logger = logging.getLogger("trunk_service")
logger.setLevel(logging.INFO)

# Force output to stdout for better visibility in logs
if not logger.handlers:
    handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    handler.setFormatter(formatter)
    logger.addHandler(handler)

class TrunkService:
    """
    Service class responsible for managing SIP trunks (Twilio) and integrating them with LiveKit.
    Handles idempotent creation, updates, and configuration of inbound/outbound trunks and dispatch rules.
    """
    
    def __init__(self, account_sid, auth_token):
        """
        Initialize the TrunkService with Twilio credentials.

        Args:
            account_sid (str): Twilio Account SID.
            auth_token (str): Twilio Auth Token.
        """
        self.client = Client(account_sid, auth_token)
        self.account_sid = account_sid

    def create_trunk_async(self, user_id, config_id, friendly_name, sip_username, sip_password):
        """
        Orchestrates the complete setup of a SIP Trunk:
        1. Verifies phone number ownership.
        2. SMART SEARCH: Finds existing reusable trunks (by phone number or name) to avoid limits.
        3. Creates a new trunk if needed.
        4. Configures Termination (SIP Domain) and Origination (LiveKit URI).
        5. Manages SIP Credentials (creates or reuses credential lists).
        6. Associates the phone number with the trunk.
        7. Calls LiveKit SDK to create corresponding Inbound/Outbound trunks.
        8. Updates the database configuration.

        Args:
            user_id (str): The ID of the user owning the config.
            config_id (str): The ID of the TwilioConfig record.
            friendly_name (str): Desired friendly name for the trunk.
            sip_username (str): SIP username for authentication.
            sip_password (str): SIP password for authentication.
        """
        db = get_db_session()
        try:
            # Generate trunk domain based on friendly name
            trunk_domain = f"{friendly_name.lower().replace(' ', '-')}.pstn.twilio.com"
            
            logger.info(f"🚀 [TRUNK SETUP] Starting Smart Setup")
            logger.info(f"   User: {user_id}, Target: {friendly_name}")

            # 1. Fetch Config & Phone Number
            config = db.query(TwilioConfig).filter_by(id=config_id).first()
            if not config or not config.phone_number:
                raise Exception("Phone number or config not found in DB")
            
            phone_number = config.phone_number
            logger.info(f"   📱 Target Phone: {phone_number}")

            # 2. Fetch Phone Number SID
            try:
                incoming_numbers = self.client.incoming_phone_numbers.list(phone_number=phone_number, limit=1)
                if not incoming_numbers:
                     raise Exception(f"Phone number {phone_number} not found in Twilio account")
                phone_sid = incoming_numbers[0].sid
                logger.info(f"   ✅ Phone SID: {phone_sid}")
            except TwilioRestException as e:
                 raise Exception(f"Twilio Error fetching phone: {e}")

            # 3. Check for Existing Trunk
            # SMART LOGIC: First try to find trunk by PHONE NUMBER (reuse manual trunks)
            # If not found, then check by friendly_name
            trunk_sid = None
            trunk = None
            strategy_used = None  # Track which strategy succeeded
            try:
                # Strategy 1: Find trunk by phone number (reuses manual trunks)
                logger.info(f"   🔍 Searching for trunk with phone {phone_number}...")
                existing_trunks = self.client.trunking.v1.trunks.list(limit=50)
                
                for t in existing_trunks:
                    # Check if this trunk has our phone number associated
                    try:
                        trunk_numbers = self.client.trunking.v1.trunks(t.sid).phone_numbers.list()
                        for pn in trunk_numbers:
                            if pn.phone_number == phone_number:
                                trunk = t
                                trunk_sid = t.sid
                                strategy_used = "Phone Number Match"
                                logger.info(f"   🔄 Found Trunk by Phone Number: {trunk.friendly_name} ({trunk_sid})")
                                break
                        if trunk:
                            break
                    except:
                        continue
                
                # Strategy 2: If not found by phone, try by friendly_name
                if not trunk:
                    logger.info(f"   🔍 Searching by friendly_name: {friendly_name}...")
                    for t in existing_trunks:
                        if t.friendly_name == friendly_name:
                            trunk = t
                            trunk_sid = t.sid
                            strategy_used = "Friendly Name Match"
                            logger.info(f"   🔄 Found Trunk by Name: {trunk.friendly_name} ({trunk_sid})")
                            break
                
                # Strategy 2.5: Find trunk without numbers if user has only 1 number
                if not trunk:
                    logger.info(f"   🔍 Checking for empty trunks (Trunk Created but no number associate case)...")
                    try:
                        # Get user's total phone numbers
                        user_phone_numbers = self.client.incoming_phone_numbers.list()
                        
                        if len(user_phone_numbers) == 1:
                            logger.info(f"   📱 User has only 1 phone number - checking for empty trunks...")
                            
                            # Find trunk with NO phone numbers
                            for t in existing_trunks:
                                try:
                                    trunk_numbers = self.client.trunking.v1.trunks(t.sid).phone_numbers.list()
                                    
                                    if len(trunk_numbers) == 0:  # Trunk has NO numbers
                                        trunk = t
                                        trunk_sid = t.sid
                                        strategy_used = "Trunk create with no number Case (Empty Trunk + 1 Number)"
                                        logger.info(f"   🔄 Found Empty Trunk (trunk already but no number case): {trunk.friendly_name} ({trunk_sid})")
                                        logger.info(f"   ➕ Will associate phone number to this trunk")
                                        break
                                except:
                                    continue
                        else:
                            logger.info(f"   ℹ️  User has {len(user_phone_numbers)} numbers - skipping empty trunk check")
                    except Exception as trunk_created_no_number_added_error:
                        logger.warning(f"   ⚠️  Could not check for empty trunks: {trunk_created_no_number_added_error}")
                
                # Strategy 3: Create new trunk if nothing found
                if not trunk:
                    logger.info(f"   ➕ Creating New Trunk: {friendly_name}")
                    trunk = self.client.trunking.v1.trunks.create(
                        friendly_name=friendly_name,
                        domain_name=trunk_domain
                    )
                    trunk_sid = trunk.sid
                    strategy_used = "New Trunk Created"
                    logger.info(f"   ✅ Trunk Created: {trunk_sid}")
                
                # Summary: Log which strategy was used
                logger.info(f"\n{'='*60}")
                logger.info(f"   📋 STRATEGY USED: {strategy_used}")
                logger.info(f"   🎯 TRUNK SID: {trunk_sid}")
                logger.info(f"   🏷️  TRUNK NAME: {trunk.friendly_name if trunk else 'N/A'}")
                logger.info(f"{'='*60}\n")
                
                # Also print to console for visibility
                print(f"\n{'='*60}")
                print(f"   📋 STRATEGY USED: {strategy_used}")
                print(f"   🎯 TRUNK SID: {trunk_sid}")
                print(f"   🏷️  TRUNK NAME: {trunk.friendly_name if trunk else 'N/A'}")
                print(f"{'='*60}\n")
                    
            except TwilioRestException as e:
                # Handle Trial Account limits or other errors
                 logger.error(f"Twilio Error managing trunk: {e}")
                 # Logic for trial account fallback if 'Too many trunks' error code 21244
                 if "21244" in str(e) or "limit" in str(e).lower():
                     logger.warning("   ⚠️ Trial limit reached. Trying to find ANY existing trunk to reuse...")
                     existing_trunks = self.client.trunking.v1.trunks.list(limit=1)
                     if existing_trunks:
                         trunk = existing_trunks[0]
                         trunk_sid = trunk.sid
                         logger.info(f"   🔄 reusing found trunk (Trial fallback): {trunk.friendly_name} ({trunk_sid})")
                     else:
                         raise e
                 else:
                     raise e

            # 4. Verify/Setup Termination (SIP Domain)
            # LiveKit needs a domain to route calls OUT.
            try:
                if trunk.domain_name:
                    logger.info(f"   ✅ Termination Domain Exists: {trunk.domain_name}")
                    trunk_domain = trunk.domain_name 
                else:
                    logger.info("   ➕ Setting Termination Domain (Missing)...")
                    # Try to update the trunk with our generated domain
                    updated_trunk = self.client.trunking.v1.trunks(trunk_sid).update(
                        domain_name=trunk_domain
                    )
                    trunk.domain_name = updated_trunk.domain_name
                    logger.info(f"   ✅ Termination Domain Set: {trunk.domain_name}")
            except Exception as e:
                logger.warning(f"Error setting termination domain: {e}")
                # Don't fail completely, but LiveKit connections might be impacted

            # 5. Verify/Setup Origination (LiveKit URI)
            # LiveKit needs an origination URI for Inbound calls (Twilio -> LiveKit)
            origination_sip_uri = None
            try:
                # Get Target URI from Env
                target_uri = os.getenv("LIVEKIT_SIP_URI", "sip:sip.livekit.cloud;transport=tcp")
                
                origination_urls = self.client.trunking.v1.trunks(trunk_sid).origination_urls.list()
                
                if origination_urls:
                     # Always update the first one found to ensure it matches LIVEKIT_SIP_URI
                     existing_orig = origination_urls[0]
                     
                     logger.info(f"   🔄 Enforcing Origination URI update on {existing_orig.sid} to {target_uri}")
                     self.client.trunking.v1.trunks(trunk_sid).origination_urls(existing_orig.sid).update(
                         sip_url=target_uri,
                         enabled=True
                     )
                     origination_sip_uri = target_uri
                     logger.info(f"   ✅ Origination URI Enforced: {origination_sip_uri}")
                else:
                     logger.info("   ➕ Adding Default Origination URI (LiveKit)...")
                     # Create Origination URL
                     new_orig = self.client.trunking.v1.trunks(trunk_sid).origination_urls.create(
                         weight=10,
                         priority=10,
                         enabled=True,
                         friendly_name="LiveKit Cloud",
                         sip_url=target_uri
                     )
                     origination_sip_uri = new_orig.sip_url
                     logger.info(f"   ✅ Created Origination URI: {origination_sip_uri}")

            except Exception as e:
                logger.warning(f"Error checking/adding origination: {e}")

            # 6. Verify/Setup Credentials
            # IMPORTANT: Twilio does NOT return passwords (security), so we ALWAYS add fresh credentials
            # STRATEGY: Check DB first for existing credential_list_sid (survives trunk deletion)
            credential_list_sid = None
            try:
                # First, check if we have a credential list saved in DB
                if config.credential_list_sid:
                    logger.info(f"   🔍 Checking DB credential list: {config.credential_list_sid}")
                    try:
                        # Verify it still exists in Twilio
                        existing_list = self.client.sip.credential_lists(config.credential_list_sid).fetch()
                        credential_list_sid = config.credential_list_sid
                        logger.info(f"   ✅ DB Credential List Verified: {credential_list_sid}")
                        
                        # ADD NEW CREDENTIALS to existing list (we can't fetch old password)
                        logger.info(f"   ➕ Adding Fresh Credentials to DB list...")
                        try:
                            self.client.sip.credential_lists(credential_list_sid).credentials.create(
                                username=sip_username,
                                password=sip_password
                            )
                            logger.info(f"   ✅ Fresh Credentials Added (Username: {sip_username})")
                        except TwilioRestException as cred_error:
                            if "already exists" in str(cred_error).lower() or "21240" in str(cred_error):
                                 logger.info(f"   ✅ Credentials already exist for {sip_username}")
                            else:
                                 raise cred_error
                        
                        # Associate with trunk (if not already)
                        try:
                            self.client.trunking.v1.trunks(trunk_sid).credentials_lists.create(
                                credential_list_sid=credential_list_sid
                            )
                            logger.info(f"   ✅ Credential List Re-associated with Trunk")
                        except Exception as assoc_error:
                            # Already associated or other error
                            if "already exists" in str(assoc_error).lower():
                                logger.info(f"   ✅ Credential List already associated")
                            else:
                                logger.warning(f"   ⚠️ Association warning: {assoc_error}")
                        
                    except Exception as verify_error:
                        # Credential list deleted from Twilio, DB is stale
                        logger.warning(f"   ⚠️ DB Credential List not found in Twilio: {verify_error}")
                        credential_list_sid = None
                
                # If no DB credential list or it was deleted, check trunk
                if not credential_list_sid:
                    # Check if trunk has a credential list
                    cred_lists = self.client.trunking.v1.trunks(trunk_sid).credentials_lists.list()
                    
                    if cred_lists:
                        # Reuse existing credential list from trunk
                        credential_list_sid = cred_lists[0].sid
                        logger.info(f"   ✅ Trunk has Credential List: {credential_list_sid}")
                        
                        # ADD NEW CREDENTIALS to existing list
                        logger.info(f"   ➕ Adding Fresh Credentials to existing list...")
                        try:
                            self.client.sip.credential_lists(credential_list_sid).credentials.create(
                                username=sip_username,
                                password=sip_password
                            )
                            logger.info(f"   ✅ Fresh Credentials Added (Username: {sip_username})")
                        except TwilioRestException as cred_error:
                            if "already exists" in str(cred_error).lower() or "21240" in str(cred_error):
                                 logger.info(f"   ✅ Credentials already exist for {sip_username}")
                            else:
                                 raise cred_error
                        
                    else:
                        # Create new credential list
                        logger.info("   ➕ Creating New Credential List...")
                        random_suffix = random.randint(1000, 9999)
                        cred_list_name = f"LK-Auth-{friendly_name}-{random_suffix}"
                        cred_list = self.client.sip.credential_lists.create(friendly_name=cred_list_name)
                        credential_list_sid = cred_list.sid
                        
                        # Add Credentials
                        self.client.sip.credential_lists(credential_list_sid).credentials.create(
                            username=sip_username,
                            password=sip_password
                        )
                        
                        # Associate with trunk
                        self.client.trunking.v1.trunks(trunk_sid).credentials_lists.create(
                            credential_list_sid=credential_list_sid
                        )
                        logger.info(f"   ✅ Created & Associated Credential List: {credential_list_sid}")

            except Exception as e:
                logger.error(f"Error managing credentials: {e}")
                raise e

            # 7. Verify/Setup Phone Number
            try:
                # List numbers on trunk
                trunk_numbers = self.client.trunking.v1.trunks(trunk_sid).phone_numbers.list()
                number_associated = False
                for pn in trunk_numbers:
                    if pn.sid == phone_sid:
                        number_associated = True
                        break
                
                if number_associated:
                    logger.info(f"   ✅ Phone Number {phone_number} already associated.")
                else:
                    logger.info(f"   ➕ Associating Phone Number {phone_number}...")
                    self.client.trunking.v1.trunks(trunk_sid).phone_numbers.create(
                        phone_number_sid=phone_sid
                    )
                    logger.info("   ✅ Phone Associated")
            except Exception as e:
                logger.error(f"Error managing phone numbers: {e}")
                # Don't fail entire setup if phone overlap, but valid error to raise usually
                raise e

            # 8. Create LiveKit Trunks & Dispatch (Unified SDK)
            outbound_trunk_id = None
            inbound_trunk_id = None
            try:
                logger.info(f"   🎙️  LiveKit Trunk Setup (SDK)...")
                
                # Run the async SDK logic safely
                outbound_trunk_id, inbound_trunk_id = asyncio.run(self.manage_sip_resources_async(
                    phone_number=phone_number,
                    sip_username=sip_username,
                    sip_password=sip_password,
                    user_id=user_id,
                    trunk_domain=trunk_domain
                ))
                
                logger.info(f"   ✅ SDK Setup Complete. Outbound: {outbound_trunk_id}, Inbound: {inbound_trunk_id}")
                
            except Exception as e_sdk:
                logger.error(f"   ❌ SDK Setup Failed: {e_sdk}")
                logger.error(traceback.format_exc())

            # 9. Update Database
            logger.info("   💾 Updating Database...")
            config = db.query(TwilioConfig).filter_by(id=config_id).first()
            if config:
                config.trunk_sid = trunk_sid
                config.trunk_domain = trunk_domain
                config.credential_list_sid = credential_list_sid
                config.origination_sip_uri = origination_sip_uri
                
                if outbound_trunk_id:
                    config.livekit_trunk_id = outbound_trunk_id
                
                if inbound_trunk_id:
                    config.livekit_inbound_trunk_id = inbound_trunk_id
                
                config.trunk_status = "created"
                config.updated_at = datetime.utcnow()
                db.commit()
                logger.info(f"   🎉 Smart Setup Complete! Trunk: {trunk_sid}")

        except Exception as e:
            logger.error(f"❌ Smart Setup Failed: {e}")
            try:
                config = db.query(TwilioConfig).filter_by(id=config_id).first()
                if config:
                    config.trunk_status = "failed"
                    db.commit()
            except:
                pass
        finally:
            db.close()

    async def manage_sip_resources_async(self, phone_number, sip_username, sip_password, user_id, trunk_domain):
        """
        Creates or Updates LiveKit Outbound Trunk and Inbound Trunk using the LiveKit SDK.
        Ensures idempotency by checking for existing trunks before creation.

        Args:
            phone_number (str): The phone number associated with the trunk.
            sip_username (str): SIP authentication username.
            sip_password (str): SIP authentication password.
            user_id (str): User ID (logging/reference).
            trunk_domain (str): The SIP domain (termination URI).

        Returns:
            tuple: (outbound_trunk_id, inbound_trunk_id)
        """
        # Initialize API
        lkapi = api.LiveKitAPI(
            url=os.getenv("LIVEKIT_URL"),
            api_key=os.getenv("LIVEKIT_API_KEY"),
            api_secret=os.getenv("LIVEKIT_API_SECRET")
        )
        
        outbound_trunk_id = None
        inbound_trunk_id = None
        
        try:
            safe_phone = phone_number.replace('+', '')
            inbound_trunk_name = f"inbound-{safe_phone}"
            outbound_trunk_name = f"lk-trunk-{safe_phone}"
            
            # 0. OUTBOUND TRUNK
            # -----------------
            # Check existing trunks
            existing_out_trunks = await lkapi.sip.list_sip_outbound_trunk(api.ListSIPOutboundTrunkRequest())
            target_out_trunk = None
            
            for t in existing_out_trunks.items:
                if t.name == outbound_trunk_name:
                    target_out_trunk = t
                    logger.info(f"   🔄 Found Existing SDK Outbound Trunk: {t.sip_trunk_id}")
                    break
            
            if not target_out_trunk:
                logger.info(f"   🆕 Creating New SDK Outbound Trunk: {outbound_trunk_name}")
                req_out = api.CreateSIPOutboundTrunkRequest(
                    trunk=api.SIPOutboundTrunkInfo(
                        name=outbound_trunk_name,
                        address=trunk_domain,
                        numbers=[phone_number],
                        auth_username=sip_username,
                        auth_password=sip_password
                    )
                )
                target_out_trunk = await lkapi.sip.create_sip_outbound_trunk(req_out)
                logger.info(f"   ✅ Created SDK Outbound Trunk: {target_out_trunk.sip_trunk_id}")
            
            outbound_trunk_id = target_out_trunk.sip_trunk_id

            # 1. INBOUND TRUNK
            # ----------------
            # Check existing trunks
            existing_in_trunks = await lkapi.sip.list_sip_inbound_trunk(api.ListSIPInboundTrunkRequest())
            target_in_trunk = None
            
            for t in existing_in_trunks.items:
                if t.name == inbound_trunk_name or phone_number in t.numbers:
                    target_in_trunk = t
                    # UPDATE to sync credentials if needed
                    logger.info(f"   🔄 Updating Inbound Trunk credentials...")
                    await lkapi.sip.update_inbound_trunk(
                        trunk_id=t.sip_trunk_id,
                        trunk=api.SIPInboundTrunkInfo(
                            name=inbound_trunk_name,
                            numbers=[phone_number],
                            allowed_numbers=[]
                        )
                    )
                    logger.info(f"   ✅ Inbound Trunk Updated")
                    break
            
            if not target_in_trunk:
                logger.info(f"   🆕 Creating New SDK Inbound Trunk: {inbound_trunk_name}")
                
                req_in = api.CreateSIPInboundTrunkRequest(
                    trunk=api.SIPInboundTrunkInfo(
                        name=inbound_trunk_name,
                        numbers=[phone_number],
                        allowed_numbers=[]
                    )
                )
                target_in_trunk = await lkapi.sip.create_sip_inbound_trunk(req_in)
                logger.info(f"   ✅ Created SDK Inbound Trunk: {target_in_trunk.sip_trunk_id}")
            
            inbound_trunk_id = target_in_trunk.sip_trunk_id
            
            return outbound_trunk_id, inbound_trunk_id

        except Exception as e:
            logger.error(f"   ❌ SDK Manage Error: {e}")
            raise e
        finally:
            await lkapi.aclose()

    async def update_dispatch_rule_async(self, phone_number, agent_name, system_prompt, user_id, agent_id):
        """
        Creates or Updates the LiveKit Dispatch Rule for inbound calls.
        Configures the rule to route calls to the specified agent with provided metadata.
        
        Args:
            phone_number (str): Phone number associated with the dispatch rule.
            agent_name (str): Name of the agent (for metadata).
            system_prompt (str): System prompt for the agent (for metadata).
            user_id (str): User ID used to look up the inbound trunk ID.
            agent_id (str): Agent ID (for metadata).
        
        Returns:
            str: ID of the created/updated dispatch rule.

        Raises:
            Exception: If the user lacks a configured inbound trunk.
        """
        # Initialize API
        lkapi = api.LiveKitAPI(
            url=os.getenv("LIVEKIT_URL"),
            api_key=os.getenv("LIVEKIT_API_KEY"),
            api_secret=os.getenv("LIVEKIT_API_SECRET")
        )
        
        try:
            # Get inbound trunk ID from database
            db = get_db_session()
            try:
                config = db.query(TwilioConfig).filter_by(user_id=user_id).first()
                if not config or not config.livekit_inbound_trunk_id:
                    raise Exception(f"No inbound trunk found for user {user_id}")
                
                inbound_trunk_id = config.livekit_inbound_trunk_id
                logger.info(f"   📋 Using Inbound Trunk ID: {inbound_trunk_id}")
            finally:
                db.close()
            
            safe_phone = phone_number.replace('+', '')
            dispatch_name = f"dispatch-{safe_phone}"
            
            # Check existing dispatch rules
            existing_rules = await lkapi.sip.list_sip_dispatch_rule(api.ListSIPDispatchRuleRequest())
            target_rule = None
            
            for r in existing_rules.items:
                if r.name == dispatch_name:
                    target_rule = r
                    logger.info(f"   🔄 Found Existing SDK Dispatch Rule: {r.sip_dispatch_rule_id}")
                    break
            
            # Prepare metadata and configuration
            agent_worker_name = os.getenv("LIVEKIT_AGENT_NAME", "agent-call")
            metadata_json = json.dumps({
                "type": "inbound",
                "user_id": user_id,
                "agent_name": agent_name,
                "system_prompt": system_prompt,
                "agent": {"id": agent_id},
            })  
            
            # Define Rule Configuration
            rule_def = api.SIPDispatchRule(
                dispatch_rule_individual=api.SIPDispatchRuleIndividual(
                    room_prefix="inbound-"
                )
            )
            
            # Room Config
            room_config = api.RoomConfiguration(
                agents=[
                    api.RoomAgentDispatch(
                        agent_name=agent_worker_name,
                        metadata=metadata_json
                    )
                ]
            )

            # Delete existing rule if found (for stability - ensures fresh metadata)
            if target_rule:
                logger.info(f"   🗑️  Deleting existing Dispatch Rule: {target_rule.sip_dispatch_rule_id}")
                await lkapi.sip.delete_sip_dispatch_rule(
                    api.DeleteSIPDispatchRuleRequest(
                        sip_dispatch_rule_id=target_rule.sip_dispatch_rule_id
                    )
                )
                logger.info(f"   ✅ Old Dispatch Rule Deleted")
            
            # Always create fresh dispatch rule
            logger.info(f"   🆕 Creating SDK Dispatch Rule: {dispatch_name}")
            
            dispatch_result = await lkapi.sip.create_sip_dispatch_rule(
                api.CreateSIPDispatchRuleRequest(
                    name=dispatch_name,
                    trunk_ids=[inbound_trunk_id],
                    rule=rule_def,
                    room_config=room_config,
                    metadata=metadata_json
                )
            )
            logger.info(f"   ✅ Dispatch Rule Created Successfully! ID: {dispatch_result.sip_dispatch_rule_id}")
            
            return dispatch_result.sip_dispatch_rule_id
            
        except Exception as e:
            logger.error(f"   ❌ Dispatch Rule Update Error: {e}")
            raise e
        finally:
            await lkapi.aclose()
