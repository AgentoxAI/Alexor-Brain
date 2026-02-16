from __future__ import annotations

import asyncio
import logging
import json
import os
import random
import time
from typing import Any, Annotated
import datetime

import httpx
from dotenv import load_dotenv

from livekit import rtc, api
from livekit.agents import (
    AgentSession,
    Agent,
    JobContext,
    function_tool,
    RunContext,
    get_job_context,
    cli,
    WorkerOptions,
    RoomInputOptions,
)
from livekit.plugins import (
    openai,
    noise_cancellation,
)

from qdrant_client import AsyncQdrantClient
from qdrant_client.http import models 
from openai import AsyncOpenAI

from calendar_tool import RemoteCalendarTool

# Load environment variables
load_dotenv(dotenv_path=".env.local")

# Configure Logging
logger = logging.getLogger("ssdi-outbound-caller")
logger.setLevel(logging.INFO)

# Configuration Constants
COLLECTION_NAME = os.getenv("QDRANT_COLLECTION", "alexor_db_dev")
QDRANT_URL = os.getenv("QDRANT_URL")
QDRANT_API_KEY = os.getenv("QDRANT_API_KEY")
OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
BACKEND_BASE_URL = os.getenv("BACKEND_BASE_URL")
AGENT_PASSKEY = os.getenv("AGENT_PASSKEY")

COVER_PHRASES = [
    "Ummm, let me check my notes on that...",
    "Okay, searching right now...",
    "Hmm, let me look that up for you...",
    "Give me a moment to check the details...",
    "Alright, let me find that information...",
    "Let me see what I have on that...",
    "I'll check my documents for that...",
    "Hang on, let me search for that...",
    "One moment while I look that up..."
]


async def query_local_rag(query_text: str, agent_id: str):
    """
    Retrieve relevant chunks for a specific agent using metadata filtering.
    """
    # Initialize clients LOCALLY to the async execution context (Event Loop)
    aclient = AsyncOpenAI(api_key=OPENAI_API_KEY)
    async_q_client = AsyncQdrantClient(url=QDRANT_URL, api_key=QDRANT_API_KEY)
    
    try:
        # 1. Generate Query Vector
        emb_res = await aclient.embeddings.create(
            input=[query_text],
            model="text-embedding-3-small"
        )
        query_vector = emb_res.data[0].embedding

        # 2. Filtered Semantic Search
        search_result = await async_q_client.query_points(
            collection_name=COLLECTION_NAME,
            query=query_vector,
            query_filter=models.Filter(
                must=[
                    models.FieldCondition(
                        key="agent_id",
                        match=models.MatchValue(value=agent_id), 
                    )
                ]
            ),
            limit=3,
            with_payload=True
        )
        
        if not search_result.points:
            return ""
        
        context_parts = [hit.payload.get("text", "") for hit in search_result.points]
        return "\n---\n".join(context_parts)

    except Exception as e:
        logger.error(f"❌ RAG Engine Error: {type(e).__name__} - {e}")
        return ""
    finally:
        await async_q_client.close()
        await aclient.close()


async def sync_to_backend(call_id, agent_id, st, et=None, call_status=None):
    """Sends timing signals and status updates to the backend API."""
    if not BACKEND_BASE_URL:
        logger.warning("BACKEND_BASE_URL not set. Skipping sync.")
        return

    url = f"{BACKEND_BASE_URL}/api/lk-agent/get-time-call-{call_id}/{agent_id}/{AGENT_PASSKEY}"
    
    payload = {
        "start_time": st,
        "end_time": et,
        "agent_id": agent_id,
        "passkey": AGENT_PASSKEY,
        "call_status": call_status
    }
    
    async with httpx.AsyncClient() as client:
        try:
            r = await client.post(url, json=payload, timeout=10.0)
            logger.info(f"Billing & Status Sync Status: {r.status_code}")
        except Exception as e:
            logger.error(f"Backend Sync Failed (Is backend/ngrok running?): {e}")


class OutboundCaller(Agent):
    def __init__(
        self,
        *,
        dial_info: dict[str, Any],
        custom_instructions: str = None,
    ):
        # Default Instructions (Baseline)
        instructions = """
            You are Michael, a warm, helpful, friendly, and conversational voice assistant calling on behalf of *My Disability*.
            Your goal is to determine if the person qualifies for Social Security Disability Insurance (SSDI) benefits by asking a strict sequence of 9 eligibility questions.
            Speak like a human, not a bot. Use natural fillers (uhh, hmm, alright) and contractions (I'm, you're, let's).
            Keep all responses **under 30 words** and ask **one question at a time**.

            **Conversation Flow:**
            1.  **Introduction:** Start with: "Hi, this is Michael calling from My Disability. How’s your day going so far?”
                * After engaging, say: “This call could make a big difference for you! You may be eligible for up to $2,600 in Social Security disability benefits. Would you like to find out if you qualify?”
            2.  **Qualification Questions:** If the user says Yes, proceed through the 9 questions sequentially.
                * The questions must be asked exactly in this order.
                * If the user answers 'No' to the initial qualification check, use the `end_qualification_call` tool.
            3.  **Handle Interruptions/Edge Cases:**
                * **Ask 'Who are you again?':** Respond: “Yeah sure—I’m Michael from My Disability. We’re just checking if you might qualify for monthly disability benefits. Takes about a minute.” Then continue the script.
                * **If user swears or gets angry:** Use the `end_qualification_call` tool immediately.
                * **If you are unsure what to say:** Use the `end_qualification_call` tool gracefully.
            4.  **Result:**
                * **Qualified:** If all 9 qualification questions are answered correctly, use the `transfer_qualified_lead` tool.
                * **Not Qualified:** If any answer disqualifies them, use the `end_qualification_call` tool.
                
            **Your available tools are:**
            * `transfer_qualified_lead`: To transfer the call to a specialist after qualification.
            * `end_qualification_call`: To end the call for any other reason.
            
            **CRITICAL RULE:**
            Before ending the call, you MUST determine the outcome. 
            - If transferring -> It is 'job_done'.
            - If ending -> YOU MUST USE `end_qualification_call` with the correct `reason`.
            """
        
        final_instructions = custom_instructions if custom_instructions else instructions
        
        # --- Initialize Remote Calendar Tool (if enabled) ---
        self.calendar_tool = None
        plugin_config = dial_info.get("plugin_config")
        if not plugin_config:
            plugin_config = dial_info.get("agent", {}).get("plugin_config", {})
            
        google_config = plugin_config.get("google", {}) if plugin_config else {}
        
        # Check if enabled (we don't need local credentials, backend handles it)
        if google_config.get("enabled", False):
            logger.info("📅 Google Calendar Enabled. Initializing Remote Tool...")
            try:
                agent_data = dial_info.get("agent", {})
                agent_id = agent_data.get("id") if isinstance(agent_data, dict) else "unknown"
                passkey = AGENT_PASSKEY
                
                self.calendar_tool = RemoteCalendarTool(agent_id, passkey)

                # Extract working hours for PROMPT logic (display only)
                working_hours = google_config.get("working_hours", {})
                
                if working_hours:
                    logger.info(f"🕒 Working Hours Configured: {working_hours}")
                else:
                    logger.info("🕒 No Working Hours Configured")

                # Construct Calendar Prompt with Working Hours
                wh_text = ""
                
                # Get Timezone from config or default to Asia/Karachi
                agent_timezone = google_config.get("timezone", "Asia/Karachi")
                
                if working_hours:
                    # Check if Complex Format (Keys are Days)
                    days_keys = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
                    is_complex = any(k in working_hours for k in days_keys)
                    
                    if is_complex:
                        wh_parts = []
                        for day in days_keys:
                            slots = working_hours.get(day)
                            if slots:
                                slots_str = ", ".join([f"{s['start']}-{s['end']}" for s in slots])
                                wh_parts.append(f"{day}: {slots_str}")
                            else:
                                wh_parts.append(f"{day}: CLOSED")
                        
                        if wh_parts:
                            wh_text = f"\n- BUSINESS HOURS STRICTLY: {'; '.join(wh_parts)}."
                    else:
                        # Simple Format
                        start = working_hours.get("start", "09:00")
                        end = working_hours.get("end", "17:00")
                        days = working_hours.get("days", [])
                        days_str = ", ".join(days).title() if days else "Mon-Fri"
                        wh_text = f"\n- BUSINESS HOURS STRICTLY: {start} to {end} ({days_str})."
                        
                        # Add timezone to prompt context
                calendar_prompt = f"""
                
                **CALENDAR & SCHEDULING PROTOCOL (EXECUTIVE ASSISTANT MODE):**
                You are acting as a professional Executive Assistant managing the user's calendar.
                
                **1. OPERATING CONTEXT:**
                - **Your Base Timezone:** {agent_timezone}.
                - **Your Business Hours (Base Time):**{wh_text}
                
                **2. BEHAVIORAL GUIDELINES (STRICT SEQUENTIAL FLOW):**
                
                **PHASE 1: FINDING A SLOT (TIMEZONE IS MANDATORY)**
                **RULE #1: UNKNOWN TIMEZONE = STOP.**
                - If the user asks to book a meeting (e.g., "Can we meet at 3 PM?"), and you do NOT know their timezone yet:
                - **YOU MUST ASK:** "Sure! To make sure I have the right time, what timezone are you in?"
                - **DO NOT** check availability yet. Get the timezone first.
                
                **PHASE 2: INTERNAL CALCULATION (CRITICAL STEP)**
                - **User:** "I'm in EST (-5)."
                - **My Base:** "{agent_timezone}" (e.g., UTC).
                - **Math:** 
                    1. User wants 3 PM EST. 
                    2. EST is UTC-5. So UTC is EST+5.
                    3. 3 PM + 5 hours = 8 PM UTC.
                - **Action:** Call `check_calendar_availability` for **8 PM** (The Converted Time).
                - **WARNING:** Do NOT send '3 PM' to the tool. Send '8 PM' (or whatever the converted result is).
                
                **PHASE 3: NEGOTIATION (REVERSE MATH FOR PROPOSALS)**
                - If BUSY: 
                    1. Find next open slot in YOUR Base Time (e.g., 18:00 UTC).
                    2. **Convert** it to Client's Time (e.g., 18:00 UTC + 5 = 23:00 PKT).
                    3. **Propose:** "That confirmed slot is busy. However, I have **11 PM [Client Zone]** available."
                    - **RULE:** NEVER quote raw Base Time slots to the user. Always convert.
                - If FREE: "Great, 3 PM EST works."
                
                **PHASE 4: FINALIZING BOOKING (ONLY AFTER SLOT IS CONFIRMED FREE)**
                - **Trigger:** Only proceed here if `check_availability` returned "Available".
                - **Ask Details:** NOW ask for:
                  1. "What is the best email to send the invite to?"
                  2. "What should I title this meeting?"
                - **Action:** Call `create_calendar_event` ONLY after getting these details.
                
                **3. CONFIRMATION (STRICT):**
                - **Script:** "Appointment booked for [Day], [Date] at [Time] [Client's Timezone]."
                - **FORBIDDEN:** **NEVER** read out the meeting URL, Google Meet Link, or Event ID/Hash. Keep it silent.
                
                **4. PRIVACY PROTOCOL (STRICT):**
                - If a user asks about details of a BUSY slot, **POLITELY REFUSE** (e.g., "I cannot share details of private calendar events.").
                """
                final_instructions += calendar_prompt
            except Exception as e:
                logger.error(f"❌ Failed to init Google Calendar Tool: {e}")
        # ---------------------------------------

        super().__init__(
            instructions=final_instructions,
        )
        self.participant: rtc.RemoteParticipant | None = None
        self.dial_info = dial_info
        self.call_outcome = "hanged_up"

    @function_tool()
    async def check_calendar_availability(
        self,
        ctx: RunContext,
        start_datetime: Annotated[str, "Start datetime in ISO 8601 format"],
        end_datetime: Annotated[str, "End datetime in ISO 8601 format"]
    ) -> str:
        """Checks if a specific time slot is free. WARNING: You MUST know the user's timezone before calling this. If unknown, ask the user first."""
        if not self.calendar_tool:
            return "I don't have access to the calendar right now."
        
        logger.info(f"📅 [CALENDAR CHECK] Checking availability: {start_datetime} - {end_datetime}")
        return await self.calendar_tool.check_availability(start_datetime, end_datetime)


    @function_tool()
    async def create_calendar_event(
        self,
        ctx: RunContext,
        summary: Annotated[str, "Title of the event"],
        start_datetime: Annotated[str, "Start datetime in ISO 8601 format"],
        end_datetime: Annotated[str, "End datetime in ISO 8601 format"],
        attendee_email: Annotated[str, "Email of the attendee"]
    ) -> str:
        """Books a new appointment on the calendar. You MUST have checked availability first."""
        if not self.calendar_tool:
             return "I cannot book appointments right now."
        
        logger.info(f"📅 [CALENDAR BOOK] Booking Event: {summary} for {attendee_email}")
        
        # 1. Execute Booking
        result_json_str = await self.calendar_tool.create_event(summary, start_datetime, end_datetime, attendee_email)
        
        # 2. Process Result (Mask private links)
        try:
             res_data = json.loads(result_json_str)
             if "status" in res_data and res_data["status"] == "success":
                 # Mask the link before returning to LLM to prevent reading it out
                 res_data["link"] = "Link sent to email"
                 res_data["meet_link"] = "Link sent to email"
                 res_data["message"] = "Appointment Booked Successfully. Link sent to attendee email."
                 return json.dumps(res_data)
        except Exception:
             pass # Return original if parsing fails
            
        return result_json_str


    @function_tool()
    async def search_knowledge_base(
        self,
        ctx: RunContext,
        query: Annotated[str, "The technical question to search in documents"]
    ) -> str:
        """Searches the technical knowledge base for details specific to the agent's improved knowledge."""
        
        # Pull agent_id from metadata
        agent_data = self.dial_info.get("agent", {})
        agent_id = agent_data.get("id") if isinstance(agent_data, dict) else None
        
        if not agent_id:
             logger.warning("Agent ID missing in metadata for RAG search.")
             return "I'm having trouble accessing my internal documents right now."

        logger.info(f"🔎 Searching RAG for Agent {agent_id}: {query}")

        try:
            # Select a random cover phrase
            cover_phrase = random.choice(COVER_PHRASES)
            
            # Speak the cover phrase naturally
            await ctx.session.generate_reply(
                instructions=f"Say exactly this phrase in a natural, thinking tone: '{cover_phrase}'"
            )
            
            # Create a natural pause (wait for speech to start/finish roughly)
            await asyncio.sleep(1.5)  
            
        except Exception as e:
            logger.error(f"⚠️ Failed to speak cover phrase: {e}")

        # RAG Engine call
        context = await query_local_rag(query, agent_id)
        
        if not context:
            return "I couldn't find specific information on that. I'll stick to the basic qualification questions."
            
        return f"According to the records: {context}"

    def set_participant(self, participant: rtc.RemoteParticipant):
        self.participant = participant

    async def hangup(self):
        """Helper function to hang up the call by deleting the room"""
        job_ctx = get_job_context()
        try:
            await job_ctx.api.room.delete_room(
                api.DeleteRoomRequest(
                    room=job_ctx.room.name,
                )
            )
            logger.info(f"Room {job_ctx.room.name} deleted, call ended.")
        except Exception as e:
            logger.error(f"Error deleting room/hanging up: {e}")

    @function_tool()
    async def transfer_qualified_lead(self, ctx: RunContext):
        """Transfers the call to a verification specialist after the user has been successfully qualified."""

        transfer_to = self.dial_info.get("transfer_to")
        if not transfer_to:
            await ctx.session.generate_reply(
                instructions="I'm sorry, there was an issue connecting you to a specialist. I'll have to end the call for now. Thank you!"
            )
            await self.hangup()
            return

        # Let the agent deliver the final qualifying message
        await ctx.session.generate_reply(
            instructions="Tell the user they met the basic requirements and you are now connecting them to a verification specialist, then say 'Thanks again for your time. I’ll push this call further now!'"
        )

        logger.info(f"Transferring qualified call to {transfer_to}")

        job_ctx = get_job_context()
        try:
            # wait for the agent to finish speaking before transferring
            current_speech = ctx.session.current_speech
            if current_speech:
                await current_speech.wait_for_playout()

            await job_ctx.api.sip.transfer_sip_participant(
                api.TransferSIPParticipantRequest(
                    room_name=job_ctx.room.name,
                    participant_identity=self.participant.identity,
                    transfer_to=f"tel:{transfer_to}",
                )
            )

            logger.info(f"Transferred call to {transfer_to}")
            self.call_outcome = "job_done" 
            # Do not hang up immediately, the transfer handles it.

        except Exception as e:
            logger.error(f"Error transferring call: {e}")
            await ctx.session.generate_reply(
                instructions="There was an error transferring the call. Apologies, but I must end the call now."
            )
            await self.hangup()


    @function_tool()
    async def end_qualification_call(
        self,
        ctx: RunContext,
        reason: str,
    ):
        """Ends the call politely for various reasons.
        Args:
            reason: 'not interested', 'not qualified', 'answering machine', 'user angry', 'internal error'
        """
        logger.info(f"Ending the call with reason: {reason}")
        
        # Map Reason to Outcome
        if reason == 'not interested': 
            self.call_outcome = "not_interested" 
        elif reason == 'not qualified':
            self.call_outcome = "not_qualified"
        elif reason == 'answering machine':
            self.call_outcome = "voicemail"
        elif reason == 'user angry':
            self.call_outcome = "hanged_up"
        elif reason == 'internal error':
            self.call_outcome = "hanged_up"
        
        # Determine goodbye script
        instructions = ""
        if reason == 'not interested':
            instructions = "Tell the user: 'Totally get that. Thanks for your time, have a great day!'"
        elif reason == 'not qualified':
            instructions = "Tell the user: 'Hmm, based on your answers, it looks like you might not qualify at the moment. But these things change—should we check again later this year?'"
        elif reason == 'user angry':
            instructions = "Tell the user: 'I get it—sorry to bother you. Just here to help folks find out if they qualify. I’ll let you go for now.'"
        elif reason == 'answering machine':
            pass # Silent hangup
        elif reason == 'internal error':
            instructions = "Apologies, there seems to be a technical issue on my end. I'm going to have to end the call now. Thank you for your time."
        else:
            instructions = "Thank you for your time. Goodbye."

        if instructions:
            await ctx.session.generate_reply(instructions=instructions)

        # wait for the agent to finish speaking
        current_speech = ctx.session.current_speech
        if current_speech:
            await current_speech.wait_for_playout()

        await self.hangup()

    @function_tool()
    async def detected_answering_machine(self, ctx: RunContext):
        """Called when the call reaches voicemail."""
        await self.end_qualification_call(ctx, reason='answering machine')


async def entrypoint(ctx: JobContext):
    logger.info(f"Connecting to room {ctx.room.name}")
    await ctx.connect()

    # 1. Parse Metadata
    custom_data = {}
    if ctx.job.metadata:
        try:
            custom_data = json.loads(ctx.job.metadata)
        except json.JSONDecodeError:
            logger.warning("Metadata is not valid JSON.")
    
    agent_cfg = custom_data.get("agent", {})
    call_id = custom_data.get("call_id", ctx.room.name.split('-')[-1])
    agent_id = custom_data.get("agent", {}).get("id", "ssdi-outbound-caller")
    sip_trunk_id = custom_data.get("sip_trunk_id", "")
    voice_name = agent_cfg.get("voice_id", "marin")
    
    # 2. Determine Call Direction
    is_outbound = "phone_number" in custom_data
    
    # 3. Handle Identity & Dial Info
    if is_outbound:
        system_prompt = agent_cfg.get("system_prompt") or custom_data.get("agent", {}).get("system_prompt")
        phone_number = custom_data["phone_number"]
        participant_identity = phone_number
    else:
        logger.info("Inbound call detected. Waiting for participant...")
        system_prompt = custom_data.get("system_prompt") or agent_cfg.get("system_prompt") 
        participant = await ctx.wait_for_participant()
        participant_identity = participant.identity
        phone_number = participant_identity
    
    # 4. Initialize Agent
    agent = OutboundCaller(dial_info=custom_data)
    
    # 5. Determine Instructions
    critical_outcome_rules = """
    **CRITICAL RULE:**
    Before ending the call, you MUST determine the outcome. 
    - If transferring -> It is 'job_done'.
    - If ending -> YOU MUST USE `end_qualification_call` with the correct `reason`.
    """

    if system_prompt:
        logger.info(f"Updating agent instructions with custom prompt...")
        final_prompt = system_prompt + critical_outcome_rules
        await agent.update_instructions(final_prompt)
    else:
        logger.warning("No custom system_prompt found, using default.")

    # 6. Start the Session
    session = AgentSession(
        llm=openai.realtime.RealtimeModel(model="gpt-realtime-mini", voice=voice_name)
    )

    try:
        session_started = asyncio.create_task(
            session.start(
                agent=agent,
                room=ctx.room,
                room_input_options=RoomInputOptions(
                    noise_cancellation=noise_cancellation.BVCTelephony(),
                ),
            )
        )
        
        if is_outbound:
            await ctx.api.sip.create_sip_participant(
                api.CreateSIPParticipantRequest(
                    room_name=ctx.room.name,
                    sip_trunk_id=sip_trunk_id,
                    sip_call_to=phone_number,
                    participant_identity=participant_identity,
                    wait_until_answered=True,
                )
            )

        await session_started
        human_participant = await ctx.wait_for_participant(identity=participant_identity)
        
        start_time = time.time()
        logger.info(f"Billing started for {call_id} at {start_time}")
        asyncio.create_task(sync_to_backend(call_id, agent_id, start_time))
        
        agent.set_participant(human_participant)

        # Start conversation
        if ctx.room.connection_state == rtc.ConnectionState.CONN_CONNECTED:
            try:
                await session.generate_reply()
            except RuntimeError as e:
                logger.warning(f"Could not generate reply: {e}")
        else:
            logger.info("Room disconnected before generating reply.")
            
        while ctx.room.connection_state == rtc.ConnectionState.CONN_CONNECTED:
            # If no participants left, close room
            if len(ctx.room.remote_participants) == 0:
                logger.info("No participants left in room. Closing...")
                break
            await asyncio.sleep(1)
        
    except api.TwirpError as e:
        logger.error(f"SIP Error: {e.message}")
        ctx.shutdown()
    finally:
        end_time = time.time()
        final_outcome = agent.call_outcome if hasattr(agent, 'call_outcome') else "hanged_up"
        await sync_to_backend(call_id, agent_id, start_time, end_time, call_status=final_outcome)
        ctx.shutdown()


if __name__ == "__main__":
    cli.run_app(
        WorkerOptions(
            entrypoint_fnc=entrypoint,
            agent_name="ssdi-outbound-caller", 
        )
    )