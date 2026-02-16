import os
from dotenv import load_dotenv

# Load environment variables
load_dotenv(dotenv_path=".env.local")


class Config:
    """Application configuration"""
    
    # Flask
    SECRET_KEY = os.getenv("SECRET_KEY", "your-secret-key-change-in-production")
    DEBUG = os.getenv("PYTHONDEBUG", False)
    
    # Database
    DATABASE_URL = os.getenv("DATABASE_URL")
    AUDIT_DB = os.getenv("AUDIT_DB")
    
    # Ensure SSL mode is set for Neon (required for cloud PostgreSQL)
    if DATABASE_URL and "sslmode" not in DATABASE_URL:
        SQLALCHEMY_DATABASE_URI = f"{DATABASE_URL}?sslmode=require"
    else:
        SQLALCHEMY_DATABASE_URI = DATABASE_URL

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {
        "pool_pre_ping": True,  # Verify connections before using
        "pool_recycle": 300,    # Recycle connections after 5 minutes (good for serverless)
        "pool_size": 5,         # Reduced for serverless databases
        "max_overflow": 10
    }
    
    # OpenAI
    OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
    
    # LiveKit
    LIVEKIT_API_KEY = os.getenv("LIVEKIT_API_KEY")
    LIVEKIT_API_SECRET = os.getenv("LIVEKIT_API_SECRET")
    LIVEKIT_URL = os.getenv("LIVEKIT_URL", "wss://your-livekit-server.com")
    LIVEKIT_AGENT_NAME = os.getenv("LIVEKIT_AGENT_NAME", "agent-call")
    
    # Pagination
    DEFAULT_PAGE_SIZE = 20
    MAX_PAGE_SIZE = 100
    
    # SMTP Configuration
    SMTP_EMAIL = os.getenv("SMTP_EMAIL")
    SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
    
    # General URLs
    BASE_URL = os.getenv("BASE_URL", "http://localhost:5001")
    COOLDOWN_MINUTES = 10  # Default cooldown period for calendar checks

    # Costs & Billing Defaults
    CALL_COST_TEST = float(os.getenv("CALL_COST_TEST", 0.05))
    CALL_COST_WEB = float(os.getenv("CALL_COST_WEB", 0.05))
    CALL_COST_INBOUND = float(os.getenv("CALL_COST_INBOUND", 0.05))
    CALL_COST_OUTBOUND = float(os.getenv("CALL_COST_OUTBOUND", 0.05))
    MINIMUM_CALL_BALANCE = float(os.getenv("MINIMUM_CALL_BALANCE", 0.05))
    
    # Security & Integration
    AGENT_PASSKEY = os.getenv("AGENT_PASSKEY")
    ZOHO_CLIENT_ID = os.getenv("ZOHO_CLIENT_ID")
    ZOHO_CLIENT_SECRET = os.getenv("ZOHO_CLIENT_SECRET")
    ZOHO_DATA_CENTER_URL = os.getenv("ZOHO_DATA_CENTER_URL", "https://accounts.zoho.com")