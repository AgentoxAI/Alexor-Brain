import requests
import time
from datetime import datetime, timedelta

class ZohoPlugin:
    """
    Handles interactions with Zoho CRM API, including authentication, token management,
    and lead management (creation and retrieval).
    """
    
    # Standard Zoho Accounts URL (Can be overridden if using .eu, .in etc)
    ACCOUNTS_URL = "https://accounts.zoho.com" 
    
    @staticmethod
    def validate_and_get_tokens(client_id, client_secret, refresh_token, data_center_url=None):
        """
        Exchanges a refresh token for a new access token to validate credentials and maintain session.

        Args:
            client_id (str): Zoho Client ID.
            client_secret (str): Zoho Client Secret.
            refresh_token (str): Persistent refresh token.
            data_center_url (str, optional): Custom data center URL (e.g., https://accounts.zoho.eu). Defaults to standard US URL.

        Returns:
            dict: Dictionary containing the new access token, expiry time, and API domain.
        
        Raises:
            Exception: If connection fails or API returns an error.
        """
        base_url = data_center_url or ZohoPlugin.ACCOUNTS_URL
        token_url = f"{base_url}/oauth/v2/token"
        
        params = {
            "refresh_token": refresh_token,
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token"
        }
        
        try:
            response = requests.post(token_url, params=params)
            data = response.json()
            
            if "error" in data:
                raise ValueError(f"Zoho Error: {data.get('error')} - {data.get('error_description')}")
            
            if "access_token" not in data:
                raise ValueError("No access_token returned. Verify Refresh Token.")
                
            # Calculate Expiry (usually 3600 seconds)
            expires_in = data.get("expires_in", 3600)
            expiry_time = (datetime.utcnow() + timedelta(seconds=expires_in)).timestamp()
            
            return {
                "access_token": data["access_token"],
                "api_domain": data.get("api_domain"), # Helpful to know where to send requests (e.g., www.zohoapis.com vs .eu)
                "token_type": data.get("token_type"),
                "expires_in": expires_in,
                "expiry_time": expiry_time
            }
            
        except Exception as e:
            raise Exception(f"Failed to connect to Zoho: {str(e)}")

    @staticmethod
    def exchange_code_for_token(client_id, client_secret, code, redirect_uri, data_center_url=None):
        """
        Exchanges an Authorization Code for initial Access and Refresh Tokens.
        
        Args:
            client_id (str): Zoho Client ID.
            client_secret (str): Zoho Client Secret.
            code (str): The authorization code received from the callback.
            redirect_uri (str): The redirect URI used in the authorization request.
            data_center_url (str, optional): Custom data center URL.

        Returns:
            dict: Dictionary containing access_token, refresh_token, and expiry details.
        """
        base_url = data_center_url or ZohoPlugin.ACCOUNTS_URL
        token_url = f"{base_url}/oauth/v2/token"
        
        params = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "client_secret": client_secret,
            "redirect_uri": redirect_uri,
            "code": code
        }
        
        try:
            response = requests.post(token_url, params=params)
            data = response.json()
            
            if "error" in data:
                raise ValueError(f"Zoho Error: {data.get('error')} - {data.get('error_description', data.get('error'))}")
            
            if "access_token" not in data:
                raise ValueError("No access_token returned.")
                
            expires_in = data.get("expires_in", 3600)
            expiry_time = (datetime.utcnow() + timedelta(seconds=expires_in)).timestamp()
            
            return {
                "access_token": data["access_token"],
                "refresh_token": data.get("refresh_token"), # Important! Only returned first time or if prompt=consent was used.
                "api_domain": data.get("api_domain"),
                "token_type": data.get("token_type"),
                "expires_in": expires_in,
                "expiry_time": expiry_time
            }
        except Exception as e:
            raise Exception(f"Failed to exchange code: {str(e)}")

    @staticmethod
    def get_valid_access_token(zoho_config):
        """
        Checks if the current access token in config is valid. If expired, refreshes it automatically.
        
        Args:
            zoho_config (dict): The current Zoho configuration dictionary.

        Returns:
            tuple: (access_token (str), updated_config (dict or None)). 
                   updated_config is returned if the token was refreshed, else None.
        """
        if not zoho_config:
            raise ValueError("Zoho configuration missing")
            
        expiry = zoho_config.get("token_expiry", 0)
        current_time = datetime.utcnow().timestamp()
        
        # Buffer of 5 minutes to prevent edge-case failures
        if current_time < (expiry - 300) and zoho_config.get("access_token"):
            return zoho_config["access_token"], None
            
        # Token Expired, Refresh it
        print("🔄 Zoho Token Expired. Refreshing...")
        new_tokens = ZohoPlugin.validate_and_get_tokens(
            client_id=zoho_config["client_id"],
            client_secret=zoho_config["client_secret"],
            refresh_token=zoho_config["refresh_token"],
            data_center_url=zoho_config.get("data_center_url") # Should be saved from initial connect
        )
        
        # Update config with new token details
        zoho_config["access_token"] = new_tokens["access_token"]
        zoho_config["token_expiry"] = new_tokens["expiry_time"]
        
        return new_tokens["access_token"], zoho_config

    @staticmethod
    def get_org_id(zoho_config):
        """
        Fetches the Zoho Organization ID (zgid).
        Useful for building deep links to records (e.g., https://crm.zoho.com/crm/org{ORG_ID}/tab/Leads/{LEAD_ID}).
        
        Args:
            zoho_config (dict): Zoho configuration.

        Returns:
            tuple: (org_id (str or None), updated_config (dict or None))
        """
        access_token, updated_config = ZohoPlugin.get_valid_access_token(zoho_config)
        api_domain = zoho_config.get("api_domain", "https://www.zohoapis.com")
        
        url = f"{api_domain}/crm/v2/org"
        headers = {"Authorization": f"Zoho-oauthtoken {access_token}"}
        
        response = requests.get(url, headers=headers)
        if response.status_code != 200:
             print(f"⚠️ Failed to fetch Zoho Org ID: {response.text}")
             return None, updated_config
             
        data = response.json()
        orgs = data.get("org", [])
        if orgs:
            # Usually returns list of orgs, typically just one for standard accounts
            return orgs[0].get("zgid"), updated_config
            
        return None, updated_config

    @staticmethod
    def create_lead(zoho_config, lead_data):
        """
        Creates a new Lead in Zoho CRM.
        
        Args:
            zoho_config (dict): The configured credentials from Agent.plugin_config['zoho_crm']
            lead_data (dict): Dictionary containing lead details (name, phone, email, company, city, etc.)
        
        Returns:
            dict: A result dictionary containing status, zoho_id, and updated_config (if token refreshed).
        """
        # 1. Get Valid Token
        access_token, updated_config = ZohoPlugin.get_valid_access_token(zoho_config)
        
        # Helper to get value case-insensitively from lead_data
        def get_val(key_list):
            for k in key_list:
                if lead_data.get(k): return lead_data.get(k)
            return None

        # Last Name is mandatory in Zoho CRM
        last_name = get_val(["Last_Name", "last_name", "name"]) or "Unknown"
        
        record = {
            "Last_Name": last_name,
            "Phone": get_val(["Phone", "phone"]),
            "Email": get_val(["Email", "email"]),
            "Company": get_val(["Company", "company"]) or "Agentox Lead", 
            "City": get_val(["City", "city"])
        }
        
        first_name = get_val(["First_Name", "first_name"])
        if first_name:
            record["First_Name"] = first_name
            
        # 3. Handle Description / Custom Data
        # We consolidate extra fields into the Description for easier viewing
        description_lines = [f"Generated by Agentox AI at {datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S')}"]
        
        # Keys already mapped to specific fields
        mapped_keys = [
            "first_name", "last_name", "name", "phone", "email", "company", "city",
            "First_Name", "Last_Name", "Name", "Phone", "Email", "Company", "City"
        ]
        
        for key, value in lead_data.items():
            if key not in mapped_keys and value:
                # Format key for readability
                formatted_key = key.replace("_", " ").title()
                description_lines.append(f"{formatted_key}: {value}")
        
        record["Description"] = "\n".join(description_lines)
        
        # 4. Make API Request
        api_domain = zoho_config.get("api_domain", "https://www.zohoapis.com")
        url = f"{api_domain}/crm/v2/Leads"
        
        headers = {
            "Authorization": f"Zoho-oauthtoken {access_token}",
            "Content-Type": "application/json"
        }
        
        payload = {"data": [record]}
        
        response = requests.post(url, headers=headers, json=payload)
        
        if response.status_code not in [200, 201]:
             raise Exception(f"Zoho API Error ({response.status_code}): {response.text}")
             
        # Parse Response
        result = response.json()
        
        # Zoho returns structure: {"data": [{"code": "SUCCESS", "details": {"id": "..."}, ...}]}
        if "data" in result and len(result["data"]) > 0:
            item = result["data"][0]
            if item.get("code") == "SUCCESS":
                return {
                    "zoho_id": item["details"]["id"],
                    "status": "success",
                    "updated_config": updated_config # Return this so app can save new token if refreshed
                }
            else:
                 raise Exception(f"Zoho Business Error: {item.get('message')} ({item.get('code')})")
        
        return {"status": "unknown", "raw": result}

    @staticmethod
    def get_leads(zoho_config, limit=10):
        """
        Fetches recent leads from Zoho CRM.
        
        Args:
            zoho_config (dict): Zoho configuration.
            limit (int, optional): Number of leads to fetch. Defaults to 10.

        Returns:
            dict: Dictionary containing 'leads' list, 'org_id', and 'updated_config'.
        """
        # 1. Get Valid Token
        access_token, updated_config = ZohoPlugin.get_valid_access_token(zoho_config)
        
        # 2. Make Request
        api_domain = zoho_config.get("api_domain", "https://www.zohoapis.com")
        url = f"{api_domain}/crm/v2/Leads"
        
        params = {
            "sort_by": "Created_Time",
            "sort_order": "desc",
            "per_page": limit,
            "fields": "id,Last_Name,First_Name,Email,Phone,Company,Created_Time,Description"
        }
        
        headers = {
            "Authorization": f"Zoho-oauthtoken {access_token}"
        }
        
        response = requests.get(url, headers=headers, params=params)
        
        if response.status_code not in [200]:
             raise Exception(f"Zoho API Error: {response.text}")
             
        data = response.json()
        leads = data.get("data", [])
        
        # Fetch Org ID to help frontend build deep links
        # Optimization: We can check if zoho_config has 'org_id' cached, but for now we fetch it.
        org_id, _ = ZohoPlugin.get_org_id(updated_config or zoho_config)

        if org_id:
            for lead in leads:
                lead_id = lead.get("id")
                if lead_id:
                     lead["zoho_url"] = f"https://crm.zoho.com/crm/org{org_id}/tab/Leads/{lead_id}"

        return {
            "leads": leads,
            "org_id": org_id,
            "updated_config": updated_config
        }