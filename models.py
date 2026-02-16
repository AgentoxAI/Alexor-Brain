import enum
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    Column, String, Integer, Float, DateTime, Boolean, 
    JSON, Text, ForeignKey, Enum
)
from sqlalchemy.orm import relationship, declarative_base

Base = declarative_base()


def generate_uuid():
    """Generate a UUID string for primary keys"""
    return str(uuid.uuid4())


class User(Base):
    """User accounts and settings"""
    __tablename__ = "users"

    id = Column(String, primary_key=True, default=generate_uuid)
    first_name = Column(String(100), nullable=False)
    last_name = Column(String(100), nullable=False)
    email = Column(String(255), unique=True, nullable=False)
    password_hash = Column(String(255), nullable=True)  # Nullable for OAuth users
    reset_token = Column(String(255), nullable=True)
    reset_token_expiry = Column(DateTime, nullable=True)
    image_url = Column(String(500), nullable=True)
    plan_type = Column(String(50), default="free")
    billing_details = Column(JSON, nullable=True)
    credits_balance = Column(Float, default=0.0)
    config = Column(JSON, nullable=True, default={})
    
    # Google OAuth fields
    google_id = Column(String(255), nullable=True, index=True)
    auth_provider = Column(String(20), default="email")
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    
    # Call Recording
    call_recording = Column(Boolean, default=False, nullable=False)

    # Relationships
    twilio_config = relationship("TwilioConfig", back_populates="user", uselist=False)
    agents = relationship("Agent", back_populates="user", cascade="all, delete-orphan")
    contact_lists = relationship("ContactList", back_populates="user", cascade="all, delete-orphan")
    campaigns = relationship("Campaign", back_populates="user", cascade="all, delete-orphan")
    transactions = relationship("Transaction", back_populates="user", cascade="all, delete-orphan")
    sip_config = relationship("SipConfig", back_populates="user", uselist=False, cascade="all, delete-orphan")


class TwilioConfig(Base):
    """Twilio configuration per user"""
    __tablename__ = "twilio_configs"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    account_sid = Column(String(255), nullable=False)
    auth_token = Column(String(255), nullable=False)
    phone_number = Column(String(20), nullable=False)
    webhook_url = Column(String(500), nullable=True)
    
    # Trunk configuration fields
    trunk_sid = Column(String(255), nullable=True)  # Twilio trunk SID
    trunk_domain = Column(String(255), nullable=True)  # SIP domain
    trunk_status = Column(String(50), default="pending")  # pending, created, failed
    sip_username = Column(String(100), nullable=True)  # SIP credentials
    sip_password = Column(String(255), nullable=True)  # SIP password
    credential_list_sid = Column(String(255), nullable=True)  # Twilio Credential List SID
    origination_sip_uri = Column(String(255), nullable=True)  # Origination SIP URI
    livekit_trunk_id = Column(String(255), nullable=True)  # LiveKit Outbound SIP Trunk ID
    livekit_inbound_trunk_id = Column(String(255), nullable=True)  # LiveKit Inbound SIP Trunk ID
    
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="twilio_config")


class AgentStatus(str, enum.Enum):
    """Agent status enum"""
    ACTIVE = "Active"
    INACTIVE = "Inactive"


class Agent(Base):
    """AI agent configurations"""
    __tablename__ = "agents"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    status = Column(Enum(AgentStatus), default=AgentStatus.ACTIVE)
    type = Column(String(100), nullable=True)
    voice_id = Column(String(100), default="marin")
    voice_gender = Column(String(20), nullable=True)
    system_prompt = Column(Text, nullable=False)
    tags = Column(JSON, default=list)
    plugin_config = Column(JSON, default=dict) # Stores credentials/settings for plugins
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    rag_tool = Column(Boolean, default=False, nullable=False)

    # Relationships
    user = relationship("User", back_populates="agents")
    campaigns = relationship("Campaign", back_populates="agent")
    call_logs = relationship("CallLog", back_populates="agent")
    scheduled_events = relationship("ScheduledEvent", back_populates="agent", cascade="all, delete-orphan")
    documents = relationship("AgentDocument", back_populates="agent", cascade="all, delete-orphan")


class AgentDocument(Base):
    """Uploaded documents for RAG"""
    __tablename__ = "agent_documents"

    id = Column(String, primary_key=True, default=generate_uuid)
    agent_id = Column(String, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    filename = Column(String(255), nullable=False)
    cloudinary_url = Column(String(500), nullable=False)
    cloudinary_public_id = Column(String(255), nullable=False)
    description = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    agent = relationship("Agent", back_populates="documents")


class ContactList(Base):
    """Contact list groupings"""
    __tablename__ = "contact_lists"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="contact_lists")
    contacts = relationship("Contact", back_populates="contact_list", cascade="all, delete-orphan")
    campaigns = relationship("Campaign", back_populates="contact_list")


class Contact(Base):
    """Individual contacts"""
    __tablename__ = "contacts"

    id = Column(String, primary_key=True, default=generate_uuid)
    list_id = Column(String, ForeignKey("contact_lists.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    phone = Column(String(20), nullable=False)
    email = Column(String(255), nullable=True)
    company = Column(String(255), nullable=True)
    tags = Column(JSON, default=list)
    custom_fields = Column(JSON, default=dict)  # For dynamic fields like appointment_time
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    contact_list = relationship("ContactList", back_populates="contacts")
    call_logs = relationship("CallLog", back_populates="contact")


class CampaignStatus(str, enum.Enum):
    """Campaign status enum"""
    DRAFT = "Draft"
    IN_PROGRESS = "In Progress"
    COMPLETED = "Completed"
    FAILED = "Failed"
    PAUSED = "Paused"


class Campaign(Base):
    """Campaign configurations"""
    __tablename__ = "campaigns"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=False)
    status = Column(Enum(CampaignStatus), default=CampaignStatus.DRAFT)
    agent_id = Column(String, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True)
    contact_list_id = Column(String, ForeignKey("contact_lists.id", ondelete="SET NULL"), nullable=True)
    schedule_time = Column(DateTime, nullable=True)
    is_instant = Column(Boolean, default=False)
    max_concurrent_calls = Column(Integer, default=5)
    max_retries = Column(Integer, default=3)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="campaigns")
    agent = relationship("Agent", back_populates="campaigns")
    contact_list = relationship("ContactList", back_populates="campaigns")
    call_logs = relationship("CallLog", back_populates="campaign")


class CallDirection(str, enum.Enum):
    """Call direction enum"""
    INBOUND = "Inbound"
    OUTBOUND = "Outbound"
    TESTCALL = "Testcall"
    WEBCALL = "Webcall"


class CallStatus(str, enum.Enum):
    """Call status enum"""
    COMPLETED = "Completed"
    NO_ANSWER = "No Answer"
    BUSY = "Busy"
    FAILED = "Failed"
    IN_PROGRESS = "In Progress"


class CallSentiment(str, enum.Enum):
    """Call sentiment enum"""
    POSITIVE = "Positive"
    NEUTRAL = "Neutral"
    NEGATIVE = "Negative"


class CallLog(Base):
    """Call records and analytics"""
    __tablename__ = "call_logs"

    id = Column(String, primary_key=True, default=generate_uuid)
    campaign_id = Column(String, ForeignKey("campaigns.id", ondelete="SET NULL"), nullable=True)
    agent_id = Column(String, ForeignKey("agents.id", ondelete="SET NULL"), nullable=True)
    contact_id = Column(String, ForeignKey("contacts.id", ondelete="SET NULL"), nullable=True)
    direction = Column(Enum(CallDirection), default=CallDirection.OUTBOUND)
    status = Column(Enum(CallStatus), default=CallStatus.IN_PROGRESS)
    duration_seconds = Column(Integer, default=0)
    cost = Column(Float, default=0.0)
    sentiment = Column(Enum(CallSentiment), nullable=True)
    recording_url = Column(String(500), nullable=True)
    transcript = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    start_time = Column(DateTime, nullable=True)
    end_time = Column(DateTime, nullable=True)
    outcome = Column(String(50), nullable=True) # job_done, hanged_up, voicemail, not_qualified

    # Relationships
    campaign = relationship("Campaign", back_populates="call_logs")
    agent = relationship("Agent", back_populates="call_logs")
    contact = relationship("Contact", back_populates="call_logs")


class TransactionType(str, enum.Enum):
    """Transaction type enum"""
    CREDIT_PURCHASE = "Credit Purchase"
    REFUND = "Refund"
    ADJUSTMENT = "Adjustment"


class TransactionStatus(str, enum.Enum):
    """Transaction status enum"""
    COMPLETED = "Completed"
    PENDING = "Pending"
    FAILED = "Failed"
    CANCELLED = "Cancelled"


class Transaction(Base):
    """Payment and credit transaction records"""
    __tablename__ = "transactions"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    transaction_id = Column(String(255), unique=True, nullable=False)  # Stripe/Payment gateway ID
    amount = Column(Float, nullable=False)  # Amount in dollars
    type = Column(Enum(TransactionType, native_enum=False, length=50), default=TransactionType.CREDIT_PURCHASE)
    status = Column(Enum(TransactionStatus, native_enum=False, length=50), default=TransactionStatus.COMPLETED)
    payment_method = Column(String(50), nullable=True)  # e.g., "stripe", "paypal"
    payment_details = Column(JSON, nullable=True)  # Additional payment details (avoiding 'metadata' keyword)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="transactions")


class ScheduledEvent(Base):
    """Events scheduled by the agent"""
    __tablename__ = "scheduled_events"

    id = Column(String, primary_key=True, default=generate_uuid)
    agent_id = Column(String, ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    event_name = Column(String(255), nullable=False)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=False)
    attendees = Column(JSON, default=list) # List of emails
    google_event_link = Column(String(500), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    agent = relationship("Agent", back_populates="scheduled_events")


class SipConfig(Base):
    """Generic SIP configuration (e.g. Telnyx)"""
    __tablename__ = "sip_configs"

    id = Column(String, primary_key=True, default=generate_uuid)
    user_id = Column(String, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    name = Column(String(255), nullable=True)
    sip_host = Column(String(255), nullable=False)
    username = Column(String(255), nullable=False)
    password = Column(String(255), nullable=False)
    from_number = Column(String(50), nullable=False)
    livekit_trunk_id = Column(String(255), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # Relationships
    user = relationship("User", back_populates="sip_config")
