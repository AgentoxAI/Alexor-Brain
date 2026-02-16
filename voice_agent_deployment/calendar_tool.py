import os
import json
import httpx
import logging

# Configure Logger
logger = logging.getLogger("remote-calendar-tool")
logger.setLevel(logging.INFO)

class RemoteCalendarTool:
    """
    Client-side tool to interact with the backend Calendar API.
    Handles availability checks and event creation.
    """
    def __init__(self, agent_id: str, passkey: str):
        self.agent_id = agent_id
        self.passkey = passkey
        self.base_url = os.getenv("BACKEND_BASE_URL", "http://localhost:5001")

    async def check_availability(self, start: str, end: str) -> str:
        """
        Queries the backend to check if a time slot is available.
        """
        url = f"{self.base_url}/api/lk-agent/calendar/check"
        headers = {
            "x-agent-passkey": self.passkey, 
            "Content-Type": "application/json"
        }
        payload = {
            "agent_id": self.agent_id, 
            "start_time": start, 
            "end_time": end
        }
        
        try:
            async with httpx.AsyncClient() as client:
                logger.debug(f"[Calendar] Checking availability: {start} - {end}")
                resp = await client.post(url, json=payload, headers=headers, timeout=10.0)
                
            if resp.status_code == 200:
                return resp.text 
            else:
                logger.error(f"[Calendar] Check failed: {resp.status_code} - {resp.text}")
                return json.dumps({
                    "available": False, 
                    "message": f"Server Error: {resp.status_code}"
                })

        except Exception as e:
            logger.error(f"check_availability Connection Error: {e}")
            return json.dumps({
                "available": False, 
                "message": f"Connection Error: {str(e)}"
            })

    async def create_event(self, summary: str, start: str, end: str, email: str) -> str:
        """
        Requests the backend to book a calendar event.
        """
        url = f"{self.base_url}/api/lk-agent/calendar/book"
        headers = {
            "x-agent-passkey": self.passkey, 
            "Content-Type": "application/json"
        }
        payload = {
            "agent_id": self.agent_id, 
            "summary": summary, 
            "start_time": start, 
            "end_time": end,
            "email": email
        }
        
        try:
            async with httpx.AsyncClient() as client:
                logger.info(f"[Calendar] Booking event '{summary}' for {email}")
                resp = await client.post(url, json=payload, headers=headers, timeout=15.0)
                
            if resp.status_code == 200:
                return resp.text
            else:
                logger.error(f"[Calendar] Booking failed: {resp.status_code} - {resp.text}")
                return json.dumps({"error": f"Server Error: {resp.status_code}"})

        except Exception as e:
            logger.error(f"create_event Connection Error: {e}")
            return json.dumps({"error": f"Connection Error: {str(e)}"})
