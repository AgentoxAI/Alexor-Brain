from typing import Optional, Dict, Any
import pytz
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
import json
import datetime

# Define required Google Calendar scopes
SCOPES = ['https://www.googleapis.com/auth/calendar']

class GoogleCalendarService:
    """
    Service class to handle Google Calendar operations including authentication,
    availability checking against both Google Calendar events and custom working hours,
    and event creation.
    """
    def __init__(self, credentials_data: Dict[str, Any], working_hours: Dict[str, Any] = None, timezone: str = "UTC"):
        """
        Initialize the Google Calendar service.

        Args:
            credentials_data (Dict[str, Any]): Dictionary containing OAuth2 credentials (token, refresh_token, etc.).
            working_hours (Dict[str, Any], optional): Configuration for working hours (e.g., {"Monday": [{"start": "09:00", "end": "17:00"}]}). Defaults to None.
            timezone (str, optional): Timezone for the service and working hours checks. Defaults to "UTC".
        """
        self.creds = None
        self.timezone = timezone
        # Initialize working hours, defaulting to empty dict if None
        self.working_hours = working_hours or {} 
        
        if credentials_data:
            try:
                print(f"DEBUG: Attempting to load credentials: {list(credentials_data.keys())}")
                self.creds = Credentials.from_authorized_user_info(credentials_data, SCOPES)
                
                # Check credential validity for debugging purposes
                is_valid = self.creds.valid
                is_expired = self.creds.expired
                has_refresh = bool(self.creds.refresh_token)
                print(f"DEBUG: Credentials loaded. Valid: {is_valid}, Expired: {is_expired}, Refresh Token: {'Yes' if has_refresh else 'No'}")
            except Exception as e:
                print(f"Error loading credentials: {e}")

    def is_authenticated(self):
        """
        Check if the service has loaded credentials.
        
        Returns:
            bool: True if credentials exist, False otherwise.
        """
        return self.creds is not None

    def get_service(self):
        """
        Build and return the Google Calendar API service resource.
        Handles token refreshing if the access token is expired.

        Returns:
            googleapiclient.discovery.Resource: The authenticated Calendar API service, or None if authentication fails.
        """
        if not self.creds:
            print("DEBUG: No credentials available for get_service")
            return None
        
        # Check and refresh token if expired
        if self.creds.expired and self.creds.refresh_token:
            try:
                print("DEBUG: Token expired, refreshing...")
                self.creds.refresh(Request())
                print("DEBUG: Token refreshed successfully")
            except Exception as e:
                print(f"Error refreshing token: {e}")
                return None
        
        return build('calendar', 'v3', credentials=self.creds, cache_discovery=False)

    def _ensure_timezone(self, dt_str: str) -> str:
        """
        Ensure the datetime string has a timezone, defaulting to the service timezone if missing.
        Handles cleaning common suffixes like 'UTC' or 'GMT'.

        Args:
            dt_str (str): The datetime string to process.

        Returns:
            str: ISO 8601 formatted datetime string with timezone information.
        """
        if not dt_str:
            return dt_str
        
        # Clean common suffixes that might interfere with parsing
        if dt_str.endswith("UTC"): dt_str = dt_str[:-3].strip()
        if dt_str.endswith("GMT"): dt_str = dt_str[:-3].strip()

        # Check if the string already contains timezone information
        if 'Z' in dt_str or '+' in dt_str[-6:] or '-' in dt_str[-6:]:
             return dt_str
             
        # If naive (no timezone), localize it to the service's configured timezone
        try:
            tz = pytz.timezone(self.timezone)
            dt = datetime.datetime.fromisoformat(dt_str)
            localized = tz.localize(dt)
            return localized.isoformat()
        except Exception as e:
            # Fallback to UTC if localization fails
            return f"{dt_str}Z" 

    def _is_within_working_hours(self, dt_str: str) -> tuple[bool, str]:
        """
        Check if a given datetime falls within the defined working hours.

        Args:
            dt_str (str): The datetime string to check.

        Returns:
            tuple[bool, str]: A tuple containing (is_valid, reason_message).
                              is_valid is True if within hours or no hours defined.
                              reason_message explains why it is invalid.
        """
        if not self.working_hours:
            print("DEBUG: [Plugin] ⚠️ No Working Hours defined! Defaulting to OPEN correctly? (Should be CLOSED if user intended restrictions)")
            return True, "" # No restrictions applied if configuration is missing

        try:
            # Parse and ensure timezone for the input datetime
            dt_str_tz = self._ensure_timezone(dt_str)
            dt = datetime.datetime.fromisoformat(dt_str_tz)
            
            # Determine target timezone (from working_hours config or service default)
            target_tz_str = self.working_hours.get("timezone", self.timezone)
            try:
                target_tz = pytz.timezone(target_tz_str)
            except:
                target_tz = pytz.timezone(self.timezone)

            # Convert input time to the target working hours timezone
            dt_local = dt.astimezone(target_tz)
            day_name = dt_local.strftime("%A") # e.g. Monday
            current_time = dt_local.time()

            # Debugging information for working hours logic
            print(f"DEBUG: [Plugin] Checking Working Hours for Day: {day_name} | TZ: {target_tz_str} | LocalTime: {current_time}")
            print(f"DEBUG: [Plugin] Current Config Keys: {list(self.working_hours.keys())}")
            print(f"DEBUG: [Plugin] Working Hours Config: {self.working_hours}")
            
            # Retrieve slots for the specific day
            day_slots = self.working_hours.get(day_name)
            print(f"DEBUG: [Plugin] Slots for {day_name}: {day_slots}")

            # If day is missing or has an empty slot list, consider it closed
            if day_slots is None or (isinstance(day_slots, list) and len(day_slots) == 0):
                 msg = f"Date ({day_name}) is not a working day (No slots configured)."
                 print(f"DEBUG: ❌ {msg}")
                 return False, msg

            # Check if the time falls within any of the defined slots for the day
            valid_slot_found = False
            for slot in day_slots:
                try:
                    start_str = slot.get("start")
                    end_str = slot.get("end")
                    if not start_str or not end_str: continue

                    start_t = datetime.datetime.strptime(start_str, "%H:%M").time()
                    end_t = datetime.datetime.strptime(end_str, "%H:%M").time()
                    
                    if start_t <= current_time <= end_t:
                        valid_slot_found = True
                        print(f"DEBUG: ✅ Time {current_time} matches slot {start_str}-{end_str}")
                        break
                except Exception as e:
                    print(f"DEBUG: Error parsing slot {slot}: {e}")
                    continue
            
            if not valid_slot_found:
                 # Construct error message listing available slots
                 slots_str = ", ".join([f"{s['start']}-{s['end']}" for s in day_slots if 'start' in s])
                 msg = f"Time ({current_time.strftime('%H:%M')}) is not within valid slots for {day_name} ({slots_str})."
                 print(f"DEBUG: ❌ {msg}")
                 return False, msg
            
            return True, ""

        except Exception as e:
            print(f"Error checking working hours: {e}")
            return True, "" # Default to allow in case of error to fail open

    def list_events(self, start_datetime: str, end_datetime: str):
        """
        List calendar events within a specified time range.

        Args:
            start_datetime (str): Start time in ISO 8601 format.
            end_datetime (str): End time in ISO 8601 format.

        Returns:
            str: JSON string containing a list of events ("busy" status) or an error message.
        """
        try:
            service = self.get_service()
            if not service:
                return json.dumps({"error": "Not authenticated"})

            # Ensure consistent timezone format for queries
            start_datetime = self._ensure_timezone(start_datetime)
            end_datetime = self._ensure_timezone(end_datetime)

            events_result = service.events().list(
                calendarId='primary', 
                timeMin=start_datetime,
                timeMax=end_datetime,
                singleEvents=True,
                orderBy='startTime'
            ).execute()
            events = events_result.get('items', [])
            
            # Simplified result structure for privacy (only showing busy status)
            results = []
            for event in events:
                start = event['start'].get('dateTime', event['start'].get('date'))
                end = event['end'].get('dateTime', event['end'].get('date'))
                results.append({"status": "busy", "start": start, "end": end})
                
            return json.dumps({"events": results})
        except Exception as e:
            return json.dumps({"error": str(e)})

    def check_availability(self, start_datetime: str, end_datetime: str):
        """
        Check if a specific time slot is available for booking.
        Verifies both working hours compliance and Google Calendar availability.

        Args:
            start_datetime (str): Start time of the desired slot.
            end_datetime (str): End time of the desired slot.

        Returns:
            str: JSON string indicating availability status ("available": bool, "message": str).
        """
        
        # 1. Working Hours Check
        is_valid, reason = self._is_within_working_hours(start_datetime)
        if not is_valid:
            return json.dumps({"available": False, "message": reason})
            
        # 2. Google Calendar Check
        events_json = self.list_events(start_datetime, end_datetime)
        data = json.loads(events_json)
        
        if "error" in data:
            return json.dumps(data)
            
        if not data.get("events"):
            return json.dumps({"available": True, "message": "Slot is free."})
        else:
            return json.dumps({"available": False, "message": "Slot is occupied."})

    def create_event(self, summary: str, start_datetime: str, end_datetime: str, attendee_email: str = None):
        """
        Create a new event on the primary calendar.
        
        Args:
            summary (str): Title/Summary of the event.
            start_datetime (str): Start time in ISO 8601 format.
            end_datetime (str): End time in ISO 8601 format.
            attendee_email (str, optional): Email address of an attendee to invite.

        Returns:
            str: JSON string with the created event details (link, meet_link) or an error message.
        """
        
        # 1. Enforce Working Hours Check before booking
        print(f"DEBUG: [Plugin] Booking Attempt: {start_datetime} (Will normalize before check)")
        is_valid, reason = self._is_within_working_hours(start_datetime)
        if not is_valid:
             return json.dumps({"error": f"Cannot book: {reason}"})

        try:
            service = self.get_service()
            if not service:
                return json.dumps({"error": "Not authenticated"})
                
            event = {
                'summary': summary,
                'start': {'dateTime': self._ensure_timezone(start_datetime)}, 
                'end': {'dateTime': self._ensure_timezone(end_datetime)},
                'conferenceData': {
                    'createRequest': {
                        'requestId': f"req-{int(datetime.datetime.now().timestamp())}",
                        'conferenceSolutionKey': {'type': 'hangoutsMeet'}
                    }
                }
            }
            if attendee_email:
                event['attendees'] = [{'email': attendee_email}]

            # Add conferenceDataVersion=1 to enable Google Meet link generation
            created_event = service.events().insert(
                calendarId='primary', 
                body=event, 
                conferenceDataVersion=1
            ).execute()
            
            return json.dumps({
                "status": "success", 
                "link": created_event.get('htmlLink'),
                "meet_link": created_event.get('hangoutLink')
            })
        except Exception as e:
            return json.dumps({"error": str(e)})
