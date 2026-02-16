import ast
import asyncio
import csv
import hashlib
import io
import json
import os
import random
import re
import secrets
import smtplib
import sqlite3
import string
import subprocess
import threading
import traceback
import uuid
import webbrowser
from datetime import datetime, timedelta
from email.mime.text import MIMEText
from urllib.parse import urlencode

import bcrypt
import msal
import pytz
import requests
from flask import Flask, request, jsonify, Response, render_template, send_file
from flask_cors import CORS
from google_auth_oauthlib.flow import Flow
from twilio.rest import Client
from werkzeug.utils import secure_filename

from sqlalchemy import desc, func, or_
from sqlalchemy.orm import joinedload
from sqlalchemy.orm.attributes import flag_modified

# LiveKit Imports (Aliasing for compatibility)
from livekit import api
lk_api = api  # Alias for backward compatibility if code uses lk_api
from livekit.protocol import agent_dispatch as lk_api_structs
from livekit.protocol.sip import CreateSIPParticipantRequest

from audit_logger import AuditLogger
from config import Config
from database import get_db_session, init_db
from models import (
    User, TwilioConfig, Agent, ContactList, Contact, 
    Campaign, CallLog, AgentStatus, CampaignStatus,
    CallStatus, CallDirection, CallSentiment,
    Transaction, TransactionType, TransactionStatus,
    ScheduledEvent, SipConfig, AgentDocument
)
from plugins.google_calendar_plugin import GoogleCalendarService
from plugins.zoho import ZohoPlugin
from services.call_service import CallService
from services.trunk_service import TrunkService
from utils.auth_utils import token_required, admin_token_required
from utils.upload_and_ingest import (
    upload_file, ingest_to_qdrant, delete_agent_vectors, 
    delete_from_cloudinary, background_ingest, delete_specific_file_vectors
)





app = Flask(__name__)
app.config.from_object(Config)
CORS(app)

audit_logger = AuditLogger(Config.AUDIT_DB)

@app.after_request
def after_request_callback(response):
    paths_to_exclude = [
        '/admin/logs-view', 
        '/api/admin/logs',
        '/static/',
    ]
    
    if any(request.path.startswith(path) for path in paths_to_exclude):
        return response

    # Pass BOTH request and response here
    return audit_logger.log_request(request, response)

@app.errorhandler(Exception)
def handle_exception(e):
    error_details = {
        "error_type": type(e).__name__,
        "message": str(e),
        "traceback": traceback.format_exc()
    }

    # Create the response object first
    response = jsonify({
        "status": "error",
        "message": "Internal Server Error",
        "details": error_details
    })
    
    # Pass BOTH the global request and our new error response
    audit_logger.log_request(request, response)

    return response, 500

# Initialize database on first run
# Uncomment the line below to create tables
# init_db()

GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "your-google-client-id")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "your-google-client-secret")
GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_USERINFO_URL = "https://www.googleapis.com/oauth2/v1/userinfo?alt=json"


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================

def get_or_404(model, id, db):
    """Get object by ID or return 404"""
    obj = db.query(model).filter_by(id=id).first()
    if not obj:
        return None
    return obj


def paginate(query, page=1, per_page=20):
    """Paginate query results"""
    per_page = min(per_page, Config.MAX_PAGE_SIZE)
    offset = (page - 1) * per_page
    items = query.offset(offset).limit(per_page).all()
    total = query.count()
    
    return {
        "items": items,
        "page": page,
        "per_page": per_page,
        "total": total,
        "pages": (total + per_page - 1) // per_page
    }


# ============================================================================
# AUTHENTICATION ENDPOINTS
# ============================================================================

"""
-- SQL Queries for google authentication.
ALTER TABLE users ADD COLUMN google_id VARCHAR(255);
ALTER TABLE users ADD COLUMN auth_provider VARCHAR(20) DEFAULT 'email';
ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL;
CREATE INDEX idx_users_google_id ON users(google_id);
"""

# ============================================================================
# ENDPOINT 1: Get Google OAuth Authorization URL
# ============================================================================
@app.route("/api/auth/google/url", methods=["GET"])
def google_auth_url():
    """Generate Google OAuth authorization URL"""
    try:
        redirect_uri = request.args.get("redirect_uri")
        
        if not redirect_uri:
            return jsonify({"error": "redirect_uri is required"}), 400
        
        # Generate state for CSRF protection
        state = secrets.token_urlsafe(32)
        
        # Build Google OAuth URL
        params = {
            "client_id": GOOGLE_CLIENT_ID,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": "openid email profile",
            "access_type": "offline",
            "state": state,
            "prompt": "select_account"  # Force account selection
        }
        
        auth_url = f"{GOOGLE_AUTH_URL}?{urlencode(params)}"
        
        return jsonify({
            "url": auth_url,
            "state": state
        }), 200
        
    except Exception as e:
        return jsonify({"error": str(e)}), 400
# ============================================================================
# ENDPOINT 2: Handle Google OAuth Callback
# ============================================================================
@app.route("/api/auth/google/callback", methods=["POST"])
def google_callback():
    """Exchange Google auth code for user token"""
    db = get_db_session()
    try:
        data = request.json
        code = data.get("code")
        redirect_uri = data.get("redirect_uri")
        
        if not code or not redirect_uri:
            return jsonify({"error": "code and redirect_uri are required"}), 400
        
        # Step 1: Exchange authorization code for access token
        token_data = {
            "code": code,
            "client_id": GOOGLE_CLIENT_ID,
            "client_secret": GOOGLE_CLIENT_SECRET,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code"
        }
        
        token_response = requests.post(GOOGLE_TOKEN_URL, data=token_data)
        if not token_response.ok:
            return jsonify({"error": "Failed to exchange code for token"}), 400
        
        tokens = token_response.json()
        access_token = tokens.get("access_token")
        
        # Step 2: Get user info from Google
        headers = {"Authorization": f"Bearer {access_token}"}
        userinfo_response = requests.get(GOOGLE_USERINFO_URL, headers=headers)
        
        if not userinfo_response.ok:
            return jsonify({"error": "Failed to get user info from Google"}), 400
        
        google_user = userinfo_response.json()
        
        # Extract user data
        google_id = google_user.get("id")
        email = google_user.get("email")
        first_name = google_user.get("given_name", "")
        last_name = google_user.get("family_name", "")
        picture = google_user.get("picture")
        
        if not google_id or not email:
            return jsonify({"error": "Invalid Google user data"}), 400
        
        # Step 3: Find or create user
        # First, try to find by google_id
        user = db.query(User).filter_by(google_id=google_id).first()
        
        if not user:
            # Try to find by email (link existing account)
            user = db.query(User).filter_by(email=email).first()
            
            if user:
                # Link Google account to existing user
                user.google_id = google_id
                user.auth_provider = "both"  # Has both email and Google
                if picture and not user.image_url:
                    user.image_url = picture
            else:
                # Create new user with Google
                user = User(
                    email=email,
                    first_name=first_name,
                    last_name=last_name,
                    google_id=google_id,
                    auth_provider="google",
                    image_url=picture,
                    plan_type="payg",
                    password_hash=""  # No password for Google-only users
                )
                db.add(user)
        
        # Step 4: Generate session token (same as regular login)
        session_token = secrets.token_urlsafe(32)
        expiry = datetime.utcnow() + timedelta(hours=1)  # Token valid for 1 hour
        
        user.reset_token = session_token
        user.reset_token_expiry = expiry
        db.commit()
        
        # Step 5: Return same format as regular login
        return jsonify({
            "token": session_token,
            "user": {
                "id": user.id,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "email": user.email,
                "image_url": user.image_url,
                "plan_type": user.plan_type
            },
            "message": "Login successful"
        }), 200
        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()

@app.route("/api/auth/register", methods=["POST"])
def register():
    """Register a new user"""
    db = get_db_session()
    try:
        data = request.json
        
        # Check if email already exists
        existing_user = db.query(User).filter_by(email=data["email"]).first()
        if existing_user:
            return jsonify({"error": "Email already registered"}), 400
        
        # Hash password
       
        password_hash = bcrypt.hashpw(data["password"].encode('utf-8'), bcrypt.gensalt()).decode('utf-8')

       
        session_token = secrets.token_urlsafe(32)
        expiry = datetime.utcnow() + timedelta(hours=1)  # Token valid for 1 hour
        
        # Create user
        user = User(
            first_name=data["first_name"],
            last_name=data["last_name"],
            email=data["email"],
            password_hash=password_hash,
            image_url=data.get("image_url"),
            plan_type=data.get("plan_type", "payg"),
            reset_token=session_token,
            reset_token_expiry=expiry
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        
        return jsonify({
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "plan_type": user.plan_type,
            "message": "User registered successfully",
            "token": session_token,
            "reset_token_expiry": expiry
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/auth/login", methods=["POST"])
def login():
    """Login user"""
    db = get_db_session()
    try:
        data = request.json
        
        # Find user by email
        user = db.query(User).filter_by(email=data["email"]).first()
        if not user:
            return jsonify({"error": "Invalid email or password"}), 401
        
        # Verify password
        
        if not bcrypt.checkpw(data["password"].encode('utf-8'), user.password_hash.encode('utf-8')):
            return jsonify({"error": "Invalid email or password"}), 401
        
        # Generate session token (simple UUID-based token)
        
        session_token = secrets.token_urlsafe(32)
        expiry = datetime.utcnow() + timedelta(hours=1)  # Token valid for 1 hour

        user.reset_token = session_token
        user.reset_token_expiry = expiry
        db.commit()
        
        return jsonify({
            "token": session_token,
            "user": {
                "id": user.id,
                "first_name": user.first_name,
                "last_name": user.last_name,
                "email": user.email,
                "image_url": user.image_url,
                "plan_type": user.plan_type
            },
            "message": "Login successful"
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()

def send_reset_email(to_email, reset_token):
    reset_link = f"https://yourdomain.com/reset-password?token={reset_token}"
    msg = MIMEText(f"Hello,\n\nClick the link below to reset your password:\n{reset_link}\n\nThis link expires in 1 hour.")
    msg['Subject'] = "Password Reset Request"
    msg['From'] = "no-reply@yourdomain.com"
    msg['To'] = to_email

    try:
        # Using Gmail SMTP (example)
        with smtplib.SMTP_SSL('smtp.gmail.com', 465) as server:
            server.login(Config.SMTP_EMAIL, Config.SMTP_PASSWORD)  # Use environment variables in production
            server.send_message(msg)
    except Exception as e:
        print(f"Failed to send email: {e}")
        # Optionally log this error




@app.route("/api/auth/forgot-password", methods=["POST"])
def forgot_password():
    """Send password reset token via email"""
    db = get_db_session()
    try:
        data = request.json
        email = data.get("email")
        if not email:
            return jsonify({"error": "Email is required"}), 400
        
        # Find user by email
        user = db.query(User).filter_by(email=email).first()
        if not user:
            # Don't reveal if email exists for security
            return jsonify({"message": "If email exists, a reset link has been sent"}), 200
        
        # Generate reset token
        reset_token = secrets.token_urlsafe(32)
        expiry = datetime.utcnow() + timedelta(hours=1)  # Token valid for 1 hour
        
        user.reset_token = reset_token
        user.reset_token_expiry = expiry
        db.commit()
        
        # Send the reset email
        send_reset_email(user.email, reset_token)
        
        return jsonify({"message": "If email exists, a reset link has been sent"}), 200

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()
        

@app.route("/api/auth/reset-password", methods=["POST"])
def reset_password():
    """Reset password using token"""
    db = get_db_session()
    try:
        data = request.json
        
        # Find user by reset token
        user = db.query(User).filter_by(reset_token=data["reset_token"]).first()
        if not user:
            return jsonify({"error": "Invalid or expired reset token"}), 400
        
        # Check if token is expired
        if user.reset_token_expiry < datetime.utcnow():
            return jsonify({"error": "Reset token has expired"}), 400
        
        # Hash new password
       
        password_hash = bcrypt.hashpw(data["new_password"].encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        
        # Update password and clear reset token
        user.password_hash = password_hash
        user.reset_token = None
        user.reset_token_expiry = None
        user.updated_at = datetime.utcnow()
        db.commit()
        
        return jsonify({"message": "Password reset successful"}), 200
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ============================================================================
# USER ENDPOINTS
# ============================================================================

@app.route("/api/users", methods=["POST"])
@token_required
def create_user():
    """Create a new user"""
    db = get_db_session()
    try:
        data = request.json
        user = User(
            first_name=data["first_name"],
            last_name=data["last_name"],
            email=data["email"],
            image_url=data.get("image_url"),
            plan_type=data.get("plan_type", "free"),
            billing_details=data.get("billing_details")
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        
        return jsonify({
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "plan_type": user.plan_type
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/users/<user_id>", methods=["GET"])
@token_required
def get_user(user_id):
    """Get user by ID"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        return jsonify({
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "image_url": user.image_url,
            "plan_type": user.plan_type,
            "billing_details": user.billing_details
        })
    finally:
        db.close()
        

@app.route("/api/users/<user_id>", methods=["PUT"])
@token_required
def update_user(user_id):
    """Update user profile"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        data = request.json
        
        # If email is being updated, check if it's already taken
        if "email" in data and data["email"] != user.email:
            existing_user = db.query(User).filter_by(email=data["email"]).first()
            if existing_user:
                return jsonify({"error": "Email already registered"}), 400
            user.email = data["email"]
            
        user.first_name = data.get("first_name", user.first_name)
        user.last_name = data.get("last_name", user.last_name)
        user.image_url = data.get("image_url", user.image_url)
        user.billing_details = data.get("billing_details", user.billing_details)
        user.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({
            "id": user.id,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "email": user.email,
            "image_url": user.image_url,
            "plan_type": user.plan_type,
            "billing_details": user.billing_details,
            "message": "User updated successfully"
        })
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()



# ============================================================================
# BILLING / CREDITS ENDPOINTS
# ============================================================================

@app.route("/api/users/<user_id>/credits", methods=["POST"])
@token_required
def add_credits(user_id):
    """Add credits to user's account after purchase"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        data = request.json
        amount = data.get("amount")
        transaction_id = data.get("transaction_id")
        payment_method = data.get("payment_method", "stripe")
        
        if not amount or amount <= 0:
            return jsonify({"error": "Invalid amount. Must be greater than 0"}), 400
        
        if not transaction_id:
            return jsonify({"error": "transaction_id is required"}), 400
        
        # Check for duplicate transaction
        existing_txn = db.query(Transaction).filter_by(transaction_id=transaction_id).first()
        if existing_txn:
            return jsonify({"error": "Transaction already processed"}), 400
        
        # Create transaction record
        transaction = Transaction(
            user_id=user_id,
            transaction_id=transaction_id,
            amount=float(amount),
            type=TransactionType.CREDIT_PURCHASE,
            status=TransactionStatus.COMPLETED,
            payment_method=payment_method,
            payment_details=data.get("payment_details")
        )
        db.add(transaction)
        
        # Add credits to user's balance
        user.credits_balance = (user.credits_balance or 0.0) + float(amount)
        user.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({
            "user_id": user.id,
            "credits_balance": user.credits_balance,
            "amount_added": amount,
            "transaction_id": transaction_id,
            "transaction_record_id": transaction.id,
            "message": "Credits added successfully"
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/users/<user_id>/credits", methods=["GET"])
@token_required
def get_credits_balance(user_id):
    """Get user's current credit balance"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        return jsonify({
            "user_id": user.id,
            "credits_balance": user.credits_balance or 0.0,
            "plan_type": user.plan_type
        }), 200
    finally:
        db.close()


@app.route("/api/users/<user_id>/credits", methods=["PUT"])
@token_required
def update_credits(user_id):
    """Update/Purchase more credits (same as POST but using PUT for semantic clarity)"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        data = request.json
        amount = data.get("amount")
        transaction_id = data.get("transaction_id")
        payment_method = data.get("payment_method", "stripe")
        
        # if not amount:
        #     return jsonify({"error": "Invalid amount. Must be greater than 0"}), 400
        
        if not transaction_id:
            return jsonify({"error": "transaction_id is required"}), 400
        
        # Check for duplicate transaction
        existing_txn = db.query(Transaction).filter_by(transaction_id=transaction_id).first()
        if existing_txn:
            return jsonify({"error": "Transaction already processed"}), 400
        
        # Create transaction record
        transaction = Transaction(
            user_id=user_id,
            transaction_id=transaction_id,
            amount=float(amount),
            type=TransactionType.CREDIT_PURCHASE,
            status=TransactionStatus.COMPLETED,
            payment_method=payment_method,
            payment_details=data.get("payment_details")
        )
        db.add(transaction)
        
        # Add credits to existing balance
        user.credits_balance = float(amount)
        user.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({
            "user_id": user.id,
            "credits_balance": user.credits_balance,
            "amount_added": amount,
            "transaction_id": transaction_id,
            "transaction_record_id": transaction.id,
            "message": "Credits updated successfully"
        }), 200
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/users/<user_id>/total-cost", methods=["GET"])
@token_required
def get_total_cost(user_id):
    """Get total cost incurred by user's agents"""
    db = get_db_session()
    try:
        user = get_or_404(User, user_id, db)
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        # Calculate total cost from all call logs where agent belongs to this user
        
        
        result = db.query(
            func.sum(CallLog.cost).label('total_cost'),
            func.count(CallLog.id).label('total_calls')
        ).join(Agent, CallLog.agent_id == Agent.id)\
         .filter(Agent.user_id == user_id)\
         .first()
        
        total_cost = float(result.total_cost) if result.total_cost else 0.0
        total_calls = result.total_calls if result.total_calls else 0
        
        return jsonify({
            "user_id": user.id,
            "total_cost": round(total_cost, 2),
            "total_calls": total_calls,
            "credits_balance": user.credits_balance or 0.0,
            # "net_balance": round((user.credits_balance or 0.0) - total_cost, 2)
        }), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()





# ============================================================================
# GENERIC SIP TRUNK ENDPOINTS
# ============================================================================

@app.route("/api/users/<user_id>/sip", methods=["POST"])
@token_required
def configure_sip(user_id):
    """Configure reusable SIP trunk (Telnyx, Twilio BYOC, etc.)"""
    db = get_db_session()
    try:
        data = request.json
        sip_host = data.get("sip_host")
        username = data.get("username")
        password = data.get("password")
        from_number = data.get("from_number")
        
        if not all([sip_host, username, password, from_number]):
             return jsonify({"error": "Missing required fields: sip_host, username, password, from_number"}), 400

        # Upsert Logic
        config = db.query(SipConfig).filter_by(user_id=user_id).first()
        if not config:
            config = SipConfig(user_id=user_id)
            db.add(config)
        
        config.sip_host = sip_host
        config.username = username
        config.password = password
        config.from_number = from_number
        config.updated_at = datetime.utcnow()
        db.commit() # Save ID first
        
        # Now Create LiveKit Trunk
        # Name: sip-<user_id_short>
        
        user_hash = hashlib.md5(user_id.encode()).hexdigest()[:8]
        trunk_name = f"sip-{user_hash}"
        
        # Command
        cmd = [
            "lk", "sip", "outbound", "create",
            "--name", trunk_name,
            "--address", sip_host,
            "--auth-user", username,
            "--auth-pass", password,
            "--numbers", from_number
        ]
        
        # Execute
        print(f"[SIP] Creating trunk: {' '.join(cmd)}")
        result = subprocess.run(cmd, capture_output=True, text=True)
        
        lk_trunk_id = None
        if result.returncode == 0:
            # Parse ID from stdout if successful
          
            match = re.search(r"ST_[a-zA-Z0-9]+", result.stdout)
            if match:
                lk_trunk_id = match.group(0)
                config.livekit_trunk_id = lk_trunk_id
                db.commit()
                print(f"[SIP] Created trunk {lk_trunk_id}")
        else:
            if "already exists" in result.stderr or "conflict" in result.stderr.lower():
                print("[SIP] Trunk already exists. Assuming valid configuration.")
                # Ideally we would fetch the existing ID, but for now we proceed
            else:
                 return jsonify({"error": f"LiveKit CLI failed: {result.stderr}"}), 500
        
        return jsonify({
            "message": "SIP Trunk Configured Successfully",
            "sip_host": config.sip_host,
            "livekit_trunk_id": config.livekit_trunk_id or "Existing (Check Dashboard)"
        }), 200

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/users/<user_id>/customsip", methods=["GET"])
@token_required
def get_sip_config(user_id):
    """Get Custom SIP configuration for a user"""
    db = get_db_session()
    try:
        config = db.query(SipConfig).filter_by(user_id=user_id).first()
        if not config:
            return jsonify({
                "name": "",
                "sip_host": "",
                "username": "",
                "password": "",
                "from_number": "",
                "livekit_trunk_id": ""
            }), 200
        
        return jsonify({
            "id": config.id,
            "name": config.name,
            "address": config.sip_host,
            "username": config.username,
            "password": config.password,
            # "number": config.from_numbers,
            "number": config.from_number.split(",") if config.from_number else [],
            "livekit_trunk_id": config.livekit_trunk_id
        }), 200
    finally:
        db.close()

# ===========================
# CUSTOM SIP DUMMY ENDPOINT
# ===========================

@app.route("/api/users/<user_id>/customsip", methods=["POST"])
@token_required
def configure_custom_sip(user_id):
    """
    Configure Custom SIP trunk (Dummy Endpoint)
    Accepts: name, address, number (list), username, password
    """
    db = get_db_session()
    try:
        data = request.json
        name = data.get("name")
        address = data.get("address")
        numbers = data.get("number") # List of numbers

        numbers = ",".join(numbers)


        username = data.get("username")
        password = data.get("password")
        
        if not all([address, numbers, username, password]):
             return jsonify({"error": "Missing required fields: address, number, username, password"}), 400

        #if not isinstance(numbers, list) or len(numbers) == 0:
         #   return jsonify({"error": "number must be a non-empty list"}), 400

        # Upsert Logic
        config = db.query(SipConfig).filter_by(user_id=user_id).first()
        if not config:
            config = SipConfig(user_id=user_id)
            db.add(config)
        
        config.name = name
        config.sip_host = address
        config.username = username
        config.password = password
        config.from_number = numbers # Take the first number
        config.updated_at = datetime.utcnow()
        
        db.commit()
        db.refresh(config)
        numbers = numbers.split(",")
        
        return jsonify({
            "message": "Custom SIP Trunk Configured Successfully",
            "name": name,
            "address": config.sip_host,
            "number": numbers,
            "username": config.username
        }), 200

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ===========================
# ASYNC TRUNK CREATION (Twilio + LiveKit)
# ===========================

def create_trunk_async(user_id, config_id, account_sid, auth_token, friendly_name, sip_username, sip_password):
    """
    Background task to create Twilio + LiveKit trunk
    Runs in separate thread using TrunkService (SDK)
    """
    
    service = TrunkService(account_sid, auth_token)
    service.create_trunk_async(user_id, config_id, friendly_name, sip_username, sip_password)



@app.route("/api/users/<user_id>/twilio", methods=["POST"])
@token_required
def create_or_test_twilio(user_id):
    """Create or update Twilio configuration and test connection"""
    db = get_db_session()
    try:
        data = request.json
        account_sid = data.get("account_sid")
        auth_token = data.get("auth_token")
        phone_number = data.get("phone_number")
        webhook_url = data.get("webhook_url")
        force_recreate = data.get("force_recreate", False)  # Optional: force trunk recreation

        if not account_sid or not auth_token:
            return jsonify({"error": "account_sid and auth_token are required"}), 400
        
        # Auto-generate unique trunk credentials
        
        
        # Generate unique friendly name based on account_sid (not user_id)
        # This ensures each Twilio account gets a unique trunk domain
        account_hash = hashlib.md5(account_sid.encode()).hexdigest()[:8]
        friendly_name = f"Trunk-{account_hash}"
        
        # Generate unique SIP username
        sip_username = f"user-{uuid.uuid4().hex[:12]}"
        
        # Generate secure random password meeting Twilio requirements:
        # - Minimum 12 characters
        # - At least one uppercase, one lowercase, one number
        
        
        # Generate a strong password: 8 random chars + 1 upper + 1 lower + 1 digit + 3 special
        chars = string.ascii_letters + string.digits
        sip_password = ''.join(random.choice(chars) for _ in range(12))
        # Ensure it has at least one of each required type
        sip_password = (
            random.choice(string.ascii_uppercase) +
            random.choice(string.ascii_lowercase) +
            random.choice(string.digits) +
            sip_password
        )
        # Shuffle to avoid predictable pattern
        sip_password = ''.join(random.sample(sip_password, len(sip_password)))
        
        # 1. ALWAYS SAVE TO DATABASE FIRST
        # Check if config exists
        config = db.query(TwilioConfig).filter_by(user_id=user_id).first()

        if config:
            # Update existing config
            config.account_sid = account_sid
            config.auth_token = auth_token
            config.phone_number = phone_number or config.phone_number
            config.webhook_url = webhook_url or config.webhook_url
            
            # Only update SIP credentials if force recreate or trunk doesn't exist
            if force_recreate or not config.trunk_sid:
                config.sip_username = sip_username
                config.sip_password = sip_password
            
            # Reset trunk status if force recreate
            if force_recreate:
                config.trunk_status = "pending"
                config.trunk_sid = None
                config.trunk_domain = None
            
            config.updated_at = datetime.utcnow()
        else:
            # Create new config with generated credentials
            config = TwilioConfig(
                user_id=user_id,
                account_sid=account_sid,
                auth_token=auth_token,
                phone_number=phone_number,
                webhook_url=webhook_url,
                sip_username=sip_username,
                sip_password=sip_password,
                trunk_status="pending"
            )
            db.add(config)
        
        # PERSIST DATA NOW
        db.commit()
        db.refresh(config)
        config_id = config.id
        
        # 2. NOW ATTEMPT VALIDATION (If fails, data is ALREADY SAVED)
       
        
        try:
            client = Client(account_sid, auth_token)
            account = client.api.accounts(account_sid).fetch()
            
            # Validate Phone Number ownership - MANDATORY
            if not phone_number:
                # Phone number is required
                return jsonify({
                    "id": str(config.id),
                    "account_sid": account_sid,
                    "phone_number": None,
                    "status": False,
                    "error": "Phone number is required for validation"
                }), 400
            
            incoming_numbers = client.incoming_phone_numbers.list(phone_number=phone_number, limit=1)
            
            # STRICT VALIDATION: Twilio API does partial matching (e.g. '270' matches '+1270...').
            # We must verify exact match.
            is_valid = False
            if incoming_numbers:
                found_number = incoming_numbers[0].phone_number
                if found_number == phone_number:
                    is_valid = True
                else:
                    print(f"[API] Partial match found but rejected: Input={phone_number}, Found={found_number}")
            
            if not is_valid:
                # Phone number validation failed - ALL 3 MUST BE VALID
                return jsonify({
                    "id": str(config.id),
                    "account_sid": account_sid,
                    "phone_number": phone_number,
                    "status": False,
                    "error": f"Phone number {phone_number} not found (Strict match required). Did you forget the '+'?"
                }), 400 
 
            
            # Validation Success
            # Proceed to Background Trunk Creation
            
            # Check if trunk already exists (skip if already created and not force recreate)
            # IMPORTANT: Verify trunk actually exists in Twilio (handle manual deletion)
            should_skip_setup = False
            if config.trunk_status == "created" and config.trunk_sid and not force_recreate:
                # Verify trunk still exists in Twilio
                try:
                    existing_trunk = client.trunking.v1.trunks(config.trunk_sid).fetch()
                    print(f"[API] Trunk verified in Twilio: {config.trunk_sid}")
                    print(f"[API] Skipping trunk creation")
                    should_skip_setup = False
                except Exception as verify_error:
                    # Trunk deleted from Twilio but DB still shows "created"
                    print(f"[API] ⚠️ Trunk {config.trunk_sid} not found in Twilio (deleted manually?)")
                    print(f"[API] Resetting status to trigger recreation...")
                    config.trunk_status = "pending"
                    db.commit()
                    should_skip_setup = False
            
            if not should_skip_setup:
                 thread = threading.Thread(
                     target=create_trunk_async,
                     args=(user_id, config_id, account_sid, auth_token, friendly_name, sip_username, sip_password)
                 )
                 thread.daemon = True
                 thread.start()
                 
                 print(f"[API] Trunk creation started in background for user {user_id}")
                 print(f"[API] Generated credentials - Username: {sip_username}, Friendly: {friendly_name}")

            return jsonify({
                 "id": str(config.id),
                 "account_sid": config.account_sid,
                 "auth_token": config.auth_token,
                 "phone_number": config.phone_number,
                 "webhook_url": config.webhook_url,
                 "friendly_name": account.friendly_name,
                 "status": account.status == "active",  # Boolean: true if active
                 "type": account.type,
                 "trunk_deployment_status": "started"
            }), 200

        except Exception as twilio_error:
            # Twilio validation failed - BUT DATA IS SAVED
            return jsonify({
                "id": str(config.id), # Return ID so frontend knows it is saved
                "status": False,
                "error": f"Twilio authentication failed: {str(twilio_error)}",
                "message": "Configuration saved, but connection failed."
            }), 400

    except Exception as e:
        db.rollback()
        return jsonify({"error": f"Operation failed: {str(e)}"}), 400
    finally:
        db.close()
    




    
# -------------------------------
# GET: Fetch Twilio config by user_id
# -------------------------------
@app.route("/api/users/<user_id>/twilio", methods=["GET"])
@token_required
def get_twilio_config(user_id):
    """Get Twilio configuration for a user"""
    db = get_db_session()
    try:
        config = db.query(TwilioConfig).filter_by(user_id=user_id).first()
        if not config:
            # Return empty data if no config
            return jsonify({
                "id": None,
                "account_sid": "",
                "auth_token": "",
                "phone_number": "",
                "webhook_url": ""
            }), 200
        
        try:
            client = Client(config.account_sid, config.auth_token)
            account = client.api.accounts(config.account_sid).fetch()
            
            # Validate phone number as well (all 3 must be valid for status: true)
            phone_valid = False
            if config.phone_number:
                try:
                    incoming_numbers = client.incoming_phone_numbers.list(phone_number=config.phone_number, limit=1)
                    if incoming_numbers:
                        found_number = incoming_numbers[0].phone_number
                        if found_number == config.phone_number:
                            phone_valid = True
                except:
                    phone_valid = False
            
            # Status is TRUE only if account is active AND phone number is valid
            overall_status = (account.status == "active") and phone_valid
            additional = {
                "status": overall_status, 
                "friendly_name": account.friendly_name, 
                "type": account.type
            }
        except Exception as e:
            additional = {"status": False, "friendly_name": "N/A", "type": "N/A"}

        return jsonify({
            "id": str(config.id),
            "account_sid": config.account_sid,
            "auth_token": config.auth_token,
            "phone_number": config.phone_number,
            "webhook_url": config.webhook_url,
            "trunk_sid": config.trunk_sid,
            "trunk_domain": config.trunk_domain,
            "livekit_trunk_id": config.livekit_trunk_id,
            "origination_sip_uri": config.origination_sip_uri,
            "trunk_status": config.trunk_status,
            **additional
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ============================================================================
# AGENT ENDPOINTS
# ============================================================================

@app.route("/api/users/<user_id>/agents", methods=["GET"])
@token_required
def list_agents(user_id):
    """List all agents for a user"""
    db = get_db_session()
    try:
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 20, type=int)
        
        query = db.query(Agent).filter_by(user_id=user_id)
        result = paginate(query, page, per_page)
        
        items = [{
            "id": agent.id,
            "name": agent.name,
            "status": agent.status.value,
            "type": agent.type,
            "voice_id": agent.voice_id,
            "voice_gender": agent.voice_gender,
            "tags": agent.tags,
            "created_at": agent.created_at.isoformat(),
            "rag_tool": agent.rag_tool,

        } for agent in result["items"]]
        
        return jsonify({
            **result,
            "items": items
        })
    finally:
        db.close()


@app.route("/api/agents", methods=["POST"])
@token_required
def create_agent():
    """Create a new agent"""
    db = get_db_session()
    try:
        data = request.json
        agent = Agent(
            user_id=data["user_id"],
            name=data["name"],
            status=AgentStatus(data.get("status", "Active")),
            type=data.get("type"),
            voice_id=data.get("voice_id", "alloy"),
            voice_gender=data.get("voice_gender"),
            system_prompt=data["system_prompt"],
            tags=data.get("tags", []),
            rag_tool=data.get("rag_tool", False)
        )
        db.add(agent)
        db.commit()
        db.refresh(agent)
        
        return jsonify({
            "id": agent.id,
            "name": agent.name,
            "status": agent.status.value,
            "voice_id": agent.voice_id,
            "system_prompt": agent.system_prompt,
            "rag_tool": agent.rag_tool
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/agents/<agent_id>", methods=["GET"])
@token_required
def get_agent(agent_id):
    """Get agent by ID"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404
        
        return jsonify({
            "id": agent.id,
            "name": agent.name,
            "status": agent.status.value,
            "type": agent.type,
            "voice_id": agent.voice_id,
            "voice_gender": agent.voice_gender,
            "system_prompt": agent.system_prompt,
            "tags": agent.tags,
            "rag_tool": agent.rag_tool,
            "created_at": agent.created_at.isoformat()
        })
    finally:
        db.close()


@app.route("/api/agents/<agent_id>", methods=["PUT"])
@token_required
def update_agent(agent_id):
    """Update agent"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404
        
        data = request.json
        agent.name = data.get("name", agent.name)
        agent.status = AgentStatus(data.get("status", agent.status.value))
        if "rag_tool" in data:
            agent.rag_tool = data["rag_tool"]
        
        # Check if type is being updated to "inbound"
        new_type = data.get("type", agent.type)
        is_becoming_inbound = (new_type == "inbound" and agent.type != "inbound")
        
        agent.type = new_type
        agent.voice_id = data.get("voice_id", agent.voice_id)
        agent.voice_gender = data.get("voice_gender", agent.voice_gender)
        agent.system_prompt = data.get("system_prompt", agent.system_prompt)
        agent.tags = data.get("tags", agent.tags)
        agent.updated_at = datetime.utcnow()
        
        db.commit()
        # If agent is being set as inbound, update dispatch rule
        if new_type == "inbound":
            try:
                print(f"🔄 Agent {agent.name} set as INBOUND - Updating dispatch rule...")
                
                # Get user's Twilio config for phone number
                config = db.query(TwilioConfig).filter_by(user_id=agent.user_id).first()
                if not config or not config.phone_number:
                    print(f"⚠️ No Twilio config or phone number found for user {agent.user_id}")
                    return jsonify({
                        "message": "Agent updated successfully",
                        "warning": "No phone number configured. Dispatch rule not updated."
                    }), 200
                
                # Call dispatch update in background thread
                def update_dispatch_background():
                   
                    
                    async def _update():
                        try:
                            service = TrunkService(config.account_sid, config.auth_token)
                            dispatch_id = await service.update_dispatch_rule_async(
                                phone_number=config.phone_number,
                                agent_name=agent.name,
                                system_prompt=agent.system_prompt,
                                user_id=agent.user_id,
                                agent_id=agent_id   
                            )
                            print(f"✅ Dispatch rule updated: {dispatch_id}")
                        except Exception as e:
                            print(f"❌ Failed to update dispatch rule: {e}")
                    
                    asyncio.run(_update())
                
                thread = threading.Thread(target=update_dispatch_background)
                thread.daemon = True
                thread.start()
                
                print("🚀 Dispatch rule update started in background")
                
            except Exception as e:
                print(f"❌ Error initiating dispatch update: {e}")
                # Don't fail the agent update if dispatch fails
        
        return jsonify({"message": "Agent updated successfully", "rag_tool": agent.rag_tool})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()



@app.route("/api/agents/<agent_id>", methods=["DELETE"])
@token_required
def delete_agent(agent_id):
    """Delete agent"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404
        
        db.delete(agent)
        db.commit()
        
        return jsonify({"message": "Agent deleted successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()
        






@app.route("/api/livekit/webhook", methods=["POST"])
def livekit_webhook():
    """
    Handle LiveKit Webhooks to update Call Status.
    Useful for catching FAILED calls that stuck in IN_PROGRESS.
    """
    auth_token = request.headers.get('Authorization')
    if not auth_token:
        return jsonify({"error": "Missing Authorization header"}), 401
    
    # Initialize Receiver
    verifier = api.TokenVerifier(
        api_key=Config.LIVEKIT_API_KEY,
        api_secret=Config.LIVEKIT_API_SECRET
    )

    # 2. Pass the verifier to the WebhookReceiver
    receiver = api.WebhookReceiver(verifier)

    try:
        # Verify and Decode Event
        event = receiver.receive(request.data.decode('utf-8'), auth_token)
    except Exception as e:
        print(f"⚠️ Webhook verification failed: {e}")
        return jsonify({"error": "Invalid token or verification failed"}), 401
    print("**event**",event.event)
    if event.event == "room_finished":
        room_name = event.room.name
        num_participants = event.room.num_participants
        # duration = event.room.duration
        print(f"🔔 LiveKit Webhook: Room {room_name} Finished. Number of participants: {num_participants}")
        # print(f"🔔 LiveKit Webhook: Room {room_name} Finished. Duration: {duration}s")
        
        # # Logic to extract ID must match agent.py (entrypoint)
        # # Browser Call: full UUID (because agent uses metadata call_id)
        # # Inbound Call: split('-')[-1] (because agent uses fallback)
        
        if room_name.startswith("browser-call-"):
            call_id = room_name.replace("browser-call-", "")
        elif room_name.startswith("call-"):
            # CallService Outbound: call-{UUID}
            call_id = room_name.replace("call-", "")
        elif room_name.startswith("inbound-"):
            # agent.py: call_id = ctx.room.name.split('-')[-1]
            call_id = room_name.split('-')[-1]
        elif room_name.startswith("test-call-"):
            # Format: test-call-{UUID}-{RANDOM}
            # Remove "test-call-"
            temp = room_name.replace("test-call-", "")
            # Remove last 5 chars (-xxxx)
            call_id = temp.rsplit('-', 1)[0]
        else:
            call_id = room_name
            print(" CAll_id ",call_id)
            
        db = get_db_session()
        try:
            call_log = db.query(CallLog).filter_by(id=call_id).first()
            
            if call_log:
                print(f"   Found CallLog {call_log.id}, current status: {call_log.status}")
                
                # If call_log has end_time, it means Agent already synced stats. SKIP.
                if call_log.end_time:
                    print(f"   ℹ️ Call already ended at {call_log.end_time}. Skipping webhook update.")
                else:
                    # Case: Call finished but Agent didn't report end_time
                    # Mark as FAILED (Technical Issue or Crash)
                    print(f"   ❌ Call finished but no end_time found. Marking as FAILED.")
                    call_log.status = CallStatus.FAILED
                    call_log.duration_seconds = 0
                    call_log.cost = 0.0
                    call_log.end_time = datetime.now()
                    
                    db.commit()
            else:
                print(f"   ⚠️ No CallLog found for room: {room_name} (Extracted ID: {call_id})")
                
        except Exception as e:
            print(f"   ❌ Error processing webhook logic: {e}")
        finally:
            db.close()

    return jsonify({"status": "ok"}), 200

@app.route("/api/lk-agent/get-time-call-<call_id>/<agent_id>/<passkey>", methods=["POST"])
def sync_agent_timing(call_id, agent_id, passkey):
    # 1. Security Check
    if passkey != Config.AGENT_PASSKEY:
        return jsonify({"error": "Unauthorized"}), 401

    db = get_db_session()
    try:
        data = request.json or {} # Ensure data is a dict
        st_ts = data.get("start_time") 
        et_ts = data.get("end_time")
        call_status_tag = data.get("call_status") 

        call_log = db.query(CallLog).filter_by(id=call_id).first()
        if not call_log:
            return jsonify({"error": "Call log not found"}), 404

        # --- CASE A: Call Shuru Hui ---
        if st_ts and et_ts is None:
            call_log.start_time = datetime.fromtimestamp(st_ts)
            call_log.status = CallStatus.IN_PROGRESS
            flag_modified(call_log, "start_time")
            db.commit()
            return jsonify({"status": "start_recorded"}), 200

        # --- CASE B: Call Khatam Hui ---
        if et_ts is not None:
            # Agar start_time data mein nahi hai, toh DB wala purana use karein
            final_st = st_ts if st_ts else (call_log.start_time.timestamp() if call_log.start_time else None)
            
            if final_st is None:
                return jsonify({"error": "No start time found for billing"}), 400
                
            duration = et_ts - final_st
            rate = Config.CALL_COST_WEB if call_log.direction == CallDirection.INBOUND else Config.CALL_COST_OUTBOUND
            cost = (rate / 60) * duration
            
            # Update fields
            call_log.start_time = datetime.fromtimestamp(final_st)
            call_log.end_time = datetime.fromtimestamp(et_ts)
            call_log.duration_seconds = int(duration)
            call_log.cost = round(cost, 4)
            call_log.status = CallStatus.COMPLETED
            if call_status_tag:
                call_log.outcome = call_status_tag
                print(f"✅ Call Outcome Updated: {call_status_tag} for Call {call_id}")
            
            flag_modified(call_log, "start_time")
            flag_modified(call_log, "end_time")
            
            # User Balance Deduction
            agent = db.query(Agent).filter_by(id=agent_id).first()
            if agent:
                user = db.query(User).filter_by(id=agent.user_id).first()
                if user:
                    user.credits_balance = (user.credits_balance or 0.0) - cost
                    print(f"💰 Billed ${cost:.4f}. New Balance: {user.credits_balance}")
            
            db.commit()
            return jsonify({"status": "billed", "cost": cost}), 200

    except Exception as e:
        db.rollback()
        # Yahan print karein taaki exact line number pata chale
        
        traceback.print_exc()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()



@app.route("/api/browser-call/token", methods=["POST"])
@token_required
async def get_browser_call_token():
    """
    Generate a LiveKit token for a browser-based call and dispatch the agent.
    Includes balance check and database logging.
    """
    db = get_db_session() # DB session open kiya
    try:
        data = request.json or {}
        user_identity = data.get("identity", f"user-{uuid.uuid4().hex[:8]}")
        user_name = data.get("name", "Web User")
        
        # 1. Agent & User Balance Check
        agent_id = data.get("agent_id")
        user_id = None
        system_prompt = data.get("system_prompt", "You are a helpful assistant.")
        voice_id = data.get("voice_id", "marin")
        plugin_config = {}

        if agent_id:
            agent = db.query(Agent).filter_by(id=agent_id).first()
            if agent:
                # Balance Check Logic
                user = db.query(User).filter_by(id=agent.user_id).first()
                if not user or (user.credits_balance or 0) < Config.MINIMUM_CALL_BALANCE:
                    return jsonify({"error": "Insufficient Balance"}), 402
                
                print(f"ℹ️ using DB agent: {agent.name}")
                system_prompt = agent.system_prompt
                voice_id = agent.voice_id
                plugin_config = agent.plugin_config or {}
                
                agent_google = plugin_config.get("google", {})
                is_agent_google_enabled = agent_google.get("enabled", False) # Default FALSE: Only inherit if explicitly enabled
                agent_creds = agent_google.get("credentials", {})
                has_valid_agent_creds = agent_creds and agent_creds.get("refresh_token")
                
                # Logic: If Enabled AND No Creds -> Inherit User Creds
                if is_agent_google_enabled and not has_valid_agent_creds:
                    print(f"ℹ️ [BrowserCall] Agent {agent.name} lacks valid credentials (refresh_token). Attempting User inheritance...")
                    # Fallback to User Config
                    if user and user.config and "google" in user.config:
                         user_google = user.config["google"]
                         if user_google.get("credentials"):
                             # Inherit Credentials
                             contact_plugin_config = plugin_config.copy()
                             if "google" not in contact_plugin_config:
                                 contact_plugin_config["google"] = {}
                                 
                             contact_plugin_config["google"]["credentials"] = user_google["credentials"]
                             # Inherit working hours
                             contact_plugin_config["google"]["credentials"] = user_google["credentials"]
                             # Inherit working hours (Support 'availability' OR 'working_hours')
                             if "working_hours" not in contact_plugin_config["google"]:
                                 if "availability" in user_google:
                                     contact_plugin_config["google"]["working_hours"] = user_google["availability"]
                                 elif "working_hours" in user_google:
                                     contact_plugin_config["google"]["working_hours"] = user_google["working_hours"]
                                 
                             plugin_config = contact_plugin_config
                             print(f"ℹ️ [BrowserCall] Inherited Google Credentials from User for Agent {agent.name}")
                             # print(f"DEBUG [BrowserCall] Credential Keys: {list(user_google['credentials'].keys())}")
                user_id = agent.user_id
                
                final_system_prompt = agent.system_prompt
                if agent.rag_tool:
                    print(f"ℹ️ RAG Enabled for Agent {agent.name}. Appending instructions...")
                    rag_instructions = (
                       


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
                    # Correctly placed ELSE block for rag_tool=False
                    print(f"ℹ️ RAG Displayed for Agent {agent.name}. Appending restrictions...")
                    restriction_instructions = (
                        "\n\n"
                        "## TOOL ACCESS RESTRICTION (CRITICAL)\n"
                        "You DO NOT have access to any knowledge base or internal documents. "
                        "You are STRICTLY FORBIDDEN from using the 'query_knowledge_base' tool. "
                        "If asked for documents, you must state you do not have access."
                    )
                    final_system_prompt += restriction_instructions
            else:
                 print(f"⚠️ Agent ID {agent_id} not found, using defaults")

        # 2. Create Call Log (Database Entry)
        call_log = CallLog(
            agent_id=agent_id,
            direction=CallDirection.WEBCALL,
            status=CallStatus.IN_PROGRESS,
            cost=0.0,
            duration_seconds=0
        )
        db.add(call_log)
        db.commit()
        db.refresh(call_log)

        # Room name with DB ID for tracking
        room_name = f"browser-call-{call_log.id}"

        # 3. Resolve Contact from Phone (Aapki original logic)
        contact_info_meta = {"name": user_name, "identity": user_identity}
        phone_input = data.get("phone")
        if phone_input:
            contact_info_meta["phone"] = phone_input
            contact = db.query(Contact).filter_by(phone=phone_input).first()
            if contact:
                user_name = contact.name
                contact_info_meta["name"] = contact.name
                contact_info_meta["custom_fields"] = contact.custom_fields or {}
                call_log.contact_id = contact.id
                db.commit()
                
        # 4. Agent & Metadata Config (Added call_id)
        agent_config = {
            "system_prompt": final_system_prompt,
            "voice_id": voice_id,
            "model": data.get("model", "gpt-realtime-mini"),
            "name": "Browser Agent",
            "rag_tool": agent.rag_tool if agent else False,
            "plugin_config": plugin_config,
            "id": agent_id,
            "user_id": user_id 
        }
        
        metadata = {
            "call_id": str(call_log.id), # Backend sync ke liye zaroori
            "call_type": "browser", 
            "agent": agent_config,
            "contact": contact_info_meta
        }

        # 5. Dispatch & Token Generation (Aapki logic)
        livekit_api = api.LiveKitAPI(
            url=Config.LIVEKIT_URL,
            api_key=Config.LIVEKIT_API_KEY,
            api_secret=Config.LIVEKIT_API_SECRET
        )
        
        dispatch = await livekit_api.agent_dispatch.create_dispatch(
            lk_api_structs.CreateAgentDispatchRequest(
                room=room_name,
                agent_name=Config.LIVEKIT_AGENT_NAME,
                metadata=json.dumps(metadata)
            )
        )

        lk_token = lk_api.AccessToken(Config.LIVEKIT_API_KEY, Config.LIVEKIT_API_SECRET) \
            .with_identity(user_identity) \
            .with_name(user_name) \
            .with_grants(lk_api.VideoGrants(
                room_join=True,
                room=room_name,
                can_publish=True,
                can_subscribe=True
            ))
        
        return jsonify({
            "token": lk_token.to_jwt(),
            "url": Config.LIVEKIT_URL,
            "room_name": room_name,
            "call_id": call_log.id,
            "agent_dispatch_id": dispatch.id
        })

    except Exception as e:
        db.rollback()
        print(f"❌ Error generating browser token: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@app.route("/web-test")
@token_required
def web_test_page():
    """Serve the browser call test page"""
    return send_file("test_browser_call.html")

@app.route("/api/agents/<agent_id>/test-call", methods=["POST"])
@token_required
def test_agent_call(agent_id):
    """Initiate a test call for an agent using LiveKit SIP"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404
        user = db.query(User).filter_by(id=agent.user_id).first()
        if not user or (user.credits_balance or 0) < Config.MINIMUM_CALL_BALANCE: 
            return jsonify({"error": "Insufficient Balance for Test Call"}), 402
        
        data = request.json
        phone_number = data.get("phone_number")
        
        if not phone_number:
            return jsonify({"error": "Phone number is required"}), 400
        
        # Get user's Twilio config to fetch LiveKit trunk ID
        user_id = agent.user_id
        twilio_config = db.query(TwilioConfig).filter_by(user_id=user_id).first()
        
        if not twilio_config:
            return jsonify({"error": "Twilio configuration not found. Please configure Twilio first."}), 400
        
        if not twilio_config.livekit_trunk_id:
            return jsonify({"error": "LiveKit trunk not configured. Please wait for trunk setup to complete."}), 400

        call_log = CallLog(
            agent_id=agent.id,
            direction=CallDirection.TESTCALL,
            status=CallStatus.IN_PROGRESS, # Shuru mein IN_PROGRESS
            cost=0.0,
            duration_seconds=0
        )
        db.add(call_log)
        db.commit()
        db.refresh(call_log)
        
        
        # --- INHERIT GOOGLE CREDENTIALS (Test Call Fix) ---
        plugin_config = agent.plugin_config or {}
        agent_google = plugin_config.get("google", {})
        is_agent_google_enabled = agent_google.get("enabled", False) # Default FALSE
        agent_creds = agent_google.get("credentials", {})
        has_valid_agent_creds = agent_creds and agent_creds.get("refresh_token")
        
        if is_agent_google_enabled and not has_valid_agent_creds:
             print(f"ℹ️ [TestCall] Agent {agent.name} lacks valid credentials. Attempting User inheritance...")
             if user and user.config and "google" in user.config:
                 user_google = user.config["google"]
                 if user_google.get("credentials"):
                     contact_plugin_config = plugin_config.copy()
                     if "google" not in contact_plugin_config:
                         contact_plugin_config["google"] = {}
                     contact_plugin_config["google"]["credentials"] = user_google["credentials"]
                     contact_plugin_config["google"]["credentials"] = user_google["credentials"]
                     if "working_hours" not in contact_plugin_config["google"]:
                         if "availability" in user_google:
                             contact_plugin_config["google"]["working_hours"] = user_google["availability"]
                         elif "working_hours" in user_google:
                             contact_plugin_config["google"]["working_hours"] = user_google["working_hours"]
                     plugin_config = contact_plugin_config
                     print(f"ℹ️ [TestCall] Inherited Google Credentials from User for Agent {agent.name}")

        final_system_prompt = agent.system_prompt
        if agent.rag_tool:
            print(f"ℹ️ RAG Enabled for Agent {agent.name}. Appending instructions...")
            rag_instructions = (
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
            print(f"ℹ️ RAG Displayed for Agent {agent.name}. Appending restrictions...")
            restriction_instructions = (
                "\n\n"
                "## TOOL ACCESS RESTRICTION (CRITICAL)\n"
                "You DO NOT have access to any knowledge base or internal documents. "
                "You are STRICTLY FORBIDDEN from using the 'query_knowledge_base' tool. "
                "If asked for documents, you must state you do not have access."
            )
            final_system_prompt += restriction_instructions

        metadata = {
            "call_id": str(call_log.id),
            "system_prompt": final_system_prompt,
            "phone_number": phone_number,
            "sip_trunk_id": twilio_config.livekit_trunk_id,
            "agent": {
                "id": agent.id,
                "name": agent.name,
                "plugin_config": plugin_config,
                "system_prompt": final_system_prompt,
                "voice_id": agent.voice_id,
                "voice_gender": agent.voice_gender,
                "model": "gpt-realtime-mini-2025-12-15",
                "type": agent.type,
                "user_id": agent.user_id,
            },
            "contact": {
                "id": "test-contact",
                "name": "Test User",
                "phone": phone_number,
                "email": "test@example.com",
                "company": "Test Company"
            },
            "dial_info": {
                "phone_number": phone_number,
                "transfer_to": None
            },
            "is_test_call": True
        }
        
        
        
        # Generate room name
        room_name = f"test-call-{call_log.id}-{random.randint(1000, 9999)}"
        
        # Initiate LiveKit SIP call asynchronously
        print(f"\n🎙️  [TEST CALL] Initiating call to {phone_number}")
        print(f"   📞 Room: {room_name}")
        print(f"   🤖 Agent: {agent.name}")
        print(f"   🌐 Trunk ID: {twilio_config.livekit_trunk_id}")
        
        # Run LiveKit call in background thread
        def make_livekit_call():
            """Background task to initiate LiveKit call"""
            
            
            async def _call():
                try:
                    # Get LiveKit credentials from config
                    livekit_url = Config.LIVEKIT_URL
                    api_key = Config.LIVEKIT_API_KEY
                    api_secret = Config.LIVEKIT_API_SECRET
                    
                    print(f"   🔑 Using LiveKit URL: {livekit_url[:30]}...")
                    
                    # Initialize LiveKit API
                    livekit_api = api.LiveKitAPI(
                        url=livekit_url,
                        api_key=api_key,
                        api_secret=api_secret
                    )
                    
                    # Create SIP participant request
                    request = CreateSIPParticipantRequest(
                        sip_trunk_id=twilio_config.livekit_trunk_id,
                        sip_call_to=phone_number,
                        room_name=room_name,
                        participant_identity=f"caller-{random.randint(100, 999)}",
                        participant_name="AI Agent Caller",
                        participant_metadata=json.dumps(metadata),
                        krisp_enabled=True,
                        wait_until_answered=True
                    )
                    
                    print(f"   ⏳ Calling {phone_number}...")
                    
                    # Create dispatch request to trigger the agent with metadata
                    print(f"   🤖 Dispatching agent to room: {room_name}...")
                    
                    dispatch = await livekit_api.agent_dispatch.create_dispatch(
                        lk_api_structs.CreateAgentDispatchRequest(
                            room=f"test-call-{call_log.id}", # Match room name logic if needed, or keep generic
                            agent_name=Config.LIVEKIT_AGENT_NAME, # Use dynamic name
                            metadata=json.dumps(metadata)
                        )
                    )
                    
                    print(f"   ✅ Agent Dispatched! ID: {dispatch.id}")
                    
                    # Create SIP participant to connect the user
                    print(f"   ⏳ Dialing SIP Participant: {phone_number}...")
                    request = CreateSIPParticipantRequest(
                        sip_trunk_id=twilio_config.livekit_trunk_id,
                        sip_call_to=phone_number,
                        room_name=room_name,
                        participant_identity=f"caller-{random.randint(100, 999)}",
                        participant_name="User",
                        krisp_enabled=True,
                        wait_until_answered=True
                    )
                    
                    participant = await livekit_api.sip.create_sip_participant(request)
                    
                    print(f"   ✅ Call connected!")
                    print(f"      SIP Call ID: {participant.sip_call_id}")
                    print(f"      Participant ID: {participant.participant_id}")
                    print(f"      Room: {participant.room_name}\n")
                    
                    # Update call log with success
                    db_update = get_db_session()
                    try:
                        log = db_update.query(CallLog).filter_by(id=call_log.id).first()
                        if log:
                            log.status = CallStatus.COMPLETED
                            db_update.commit()
                    finally:
                        db_update.close()
                    
                    await livekit_api.aclose()
                    
                except Exception as e:
                    print(f"   ❌ Call failed: {e}\n")
                    
                    # Update call log with failure
                    db_update = get_db_session()
                    try:
                        log = db_update.query(CallLog).filter_by(id=call_log.id).first()
                        if log:
                            log.status = CallStatus.FAILED
                            db_update.commit()
                    finally:
                        db_update.close()
            
            # Run async call
            asyncio.run(_call())
        
        # Start call in background thread
        thread = threading.Thread(target=make_livekit_call)
        thread.daemon = True
        thread.start()
        
        return jsonify({
            "call_id": call_log.id,
            "room_name": room_name,
            "message": "Test call initiated successfully. Call is being placed in background.",
            "phone_number": phone_number,
            "agent": {
                "id": agent.id,
                "name": agent.name
            }
        }), 200
        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/voices", methods=["GET"])
@token_required
def get_voices():
    """Get available voices for the agent (OpenAI Realtime)"""
    voices = [
        {"id": "alloy", "name": "Alloy", "gender": "male", "sample_url": "https://cdn.openai.com/API/docs/audio/alloy.wav"},
        {"id": "ash", "name": "Ash", "gender": "male", "sample_url": "https://cdn.openai.com/API/docs/audio/ash.wav"},
        {"id": "coral", "name": "Coral", "gender": "female", "sample_url": "https://cdn.openai.com/API/docs/audio/coral.wav"},
        {"id": "echo", "name": "Echo", "gender": "male", "sample_url": "https://cdn.openai.com/API/docs/audio/echo.wav"},
        {"id": "sage", "name": "Sage", "gender": "female", "sample_url": "https://cdn.openai.com/API/docs/audio/sage.wav"},
        {"id": "shimmer", "name": "Shimmer", "gender": "female", "sample_url": "https://cdn.openai.com/API/docs/audio/shimmer.wav"},
    ]
    return jsonify({"items": voices})




# ============================================================================
# CONTACT LIST ENDPOINTS
# ============================================================================

@app.route("/api/users/<user_id>/contact-lists", methods=["GET"])
@token_required
def list_contact_lists(user_id):
    """List all contact lists for a user"""
    db = get_db_session()
    try:
        lists = db.query(ContactList).filter_by(user_id=user_id).all()
        
        return jsonify([{
            "id": lst.id,
            "name": lst.name,
            "contact_count": len(lst.contacts),
            "created_at": lst.created_at.isoformat()
        } for lst in lists])
    finally:
        db.close()


@app.route("/api/contact-lists", methods=["POST"])
@token_required
def create_contact_list():
    """Create a new contact list"""
    db = get_db_session()
    try:
        data = request.json
        contact_list = ContactList(
            user_id=data["user_id"],
            name=data["name"]
        )
        db.add(contact_list)
        db.commit()
        db.refresh(contact_list)
        
        return jsonify({
            "id": contact_list.id,
            "name": contact_list.name
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()
        
        
@app.route("/api/contact-lists/<list_id>", methods=["PUT"])
@token_required
def update_contact_list(list_id):
    """Update contact list name"""
    db = get_db_session()
    try:
        contact_list = get_or_404(ContactList, list_id, db)
        if not contact_list:
            return jsonify({"error": "Contact list not found"}), 404
            
        data = request.json
        contact_list.name = data.get("name", contact_list.name)
        db.commit()
        
        return jsonify({"message": "Contact list updated successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/contact-lists/<list_id>", methods=["DELETE"])
@token_required
def delete_contact_list(list_id):
    """Delete contact list"""
    db = get_db_session()
    try:
        contact_list = get_or_404(ContactList, list_id, db)
        if not contact_list:
            return jsonify({"error": "Contact list not found"}), 404
            
        db.delete(contact_list)
        db.commit()
        
        return jsonify({"message": "Contact list deleted successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()




# ============================================================================
# ============================================================================
# GOOGLE CALENDAR PLUGIN ENDPOINTS
# ============================================================================


@app.route("/api/google/auth-url", methods=["POST"])
@token_required
def get_google_auth_url():
    """Generate Google OAuth URL via POST request"""
    try:
        # 1. Verify credentials file exists
        credentials_path = os.path.join(os.path.dirname(__file__), 'plugins', 'credentials.json')
        if not os.path.exists(credentials_path):
            return jsonify({"error": "Server is missing plugins/credentials.json"}), 500

        # 2. Get redirect_uri from POST body
        data = request.json
        if not data or 'redirect_uri' not in data:
            return jsonify({"error": "Missing 'redirect_uri' in request body"}), 400
        
        target_redirect_uri = data['redirect_uri']
        
        SCOPES = ['https://www.googleapis.com/auth/calendar']
        
        # 3. Initialize the Flow with the provided redirect_uri
        flow = Flow.from_client_secrets_file(
            credentials_path,
            scopes=SCOPES,
            redirect_uri=target_redirect_uri
        )
        
        # 4. Generate the authorization URL
        # access_type='offline' is recommended if you need a refresh_token
        auth_url, _ = flow.authorization_url(
            access_type='offline',
            prompt='consent'
        )
        
        return jsonify({
            "url": auth_url
        })
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/agents/<agent_id>/plugins/google", methods=["POST"])
@token_required
def update_google_plugin(agent_id):
    """Update Google Calendar plugin configuration"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404

        data = request.json
        credentials = data.get("credentials")
        working_hours = data.get("working_hours")

        # Basic check
        if credentials and not all(k in credentials for k in ["client_id", "client_secret"]):
             return jsonify({"error": "Invalid credentials format"}), 400

        # Update plugin config
        current_config = agent.plugin_config or {}
        if "google" not in current_config:
            current_config["google"] = {}
        
        if credentials:
            current_config["google"]["credentials"] = credentials
        if working_hours:
            current_config["google"]["working_hours"] = working_hours
            
        agent.plugin_config = current_config
        flag_modified(agent, "plugin_config") 
        
        db.commit()
        return jsonify({"message": "Google plugin configured successfully", "config": current_config["google"]})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/plugins/google/configration", methods=["POST"])
@token_required
def configration_update_google_plugin():
    """Update User's Google Config (Global) & Toggle Enable for Agents"""
    plugin_id = "calendar"
    db = get_db_session()
    try:
        data = request.json
        user_id = data.get("user_id")
        agent_ids = data.get("agent_ids", []) # List of checked agents
        
        credentials = data.get("credentials")
        working_hours = data.get("working_hours")
        availability = data.get("availability")
        
        if not user_id:
             return jsonify({"error": "Missing 'user_id'"}), 400

        user = db.query(User).filter(User.id == user_id).first()
        if not user:
             return jsonify({"error": "User not found"}), 404
             
        # Smart Credentials Merging (Helper)
        if credentials:
            try:
                creds_path = os.path.join(os.path.dirname(__file__), 'plugins', 'credentials.json')
                if os.path.exists(creds_path):
                    with open(creds_path, 'r') as f:
                        server_creds = json.load(f)
                        installed = server_creds.get("installed") or server_creds.get("web")
                        if installed:
                            for k in ["client_id", "client_secret", "auth_uri", "token_uri"]:
                                if k not in credentials and k in installed:
                                    credentials[k] = installed[k]
            except Exception as e:
                print(f"⚠️ Failed to merge server credentials: {e}")

        # 1. Update User.config (GLOBAL SOURCE OF TRUTH)
        current_config = user.config or {}
        if "google" not in current_config:
            current_config["google"] = {}
            
        # Merge updates
        if credentials:
            current_config["google"]["credentials"] = credentials
            
        if availability:
             current_config["google"]["availability"] = availability
             # Clear old working_hours
             current_config["google"].pop("working_hours", None)
        elif working_hours:
             current_config["google"]["working_hours"] = working_hours

        # Save User Config
        user.config = current_config
        flag_modified(user, "config")
        
        # 2. Update Agents (Toggle Enabled/Disabled)
        # Fetch all agents for this user to ensure unchecked ones are disabled
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        enabled_count = 0
        
        for agent in agents:
            agent_conf = agent.plugin_config or {}
            # If agent ID is in the provided list -> ENABLE IT, else REMOVE IT
            # Since input might be strings or UUIDs, ensure comparison works
            is_checked = str(agent.id) in [str(aid) for aid in (agent_ids or [])]
            
            if is_checked:
                if "google" not in agent_conf:
                    agent_conf["google"] = {}
                agent_conf["google"]["enabled"] = True
                agent_conf["plugin_id"] = plugin_id
            else:
                # Remove google configuration entirely for unselected agents
                agent_conf.pop("google", None)
                # If plugin_id was calendar, might want to remove it too, but kept simple for now
                if agent_conf.get("plugin_id") == plugin_id:
                     agent_conf.pop("plugin_id", None)
                     
            agent.plugin_config = agent_conf
            flag_modified(agent, "plugin_config")
            
            if is_checked:
                enabled_count += 1
            
        db.commit()
        return jsonify({
            "status": "success",
            "updated_count": enabled_count,
            "total_requested": len(agent_ids),
            "errors": []
        })

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@app.route("/api/user/<user_id>/plugins", methods=["GET"])
@token_required
def get_user_configured_plugins(user_id):
    """
    Get a unique list of all plugins configured across all agents belonging to a user.
    """
    db = get_db_session()
    try:
        # 1. Verify user exists
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found"}), 404

        # 2. Fetch all agents for this user
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        
        # 3. Use a set to collect unique plugin IDs
        unique_plugins = set()

        # Check Global User Config as well (Hybrid Approach)
        user_config = user.config or {}
        if user_config.get("google", {}).get("credentials"):
             unique_plugins.add("calendar")
        if user_config.get("zoho_crm", {}).get("status") == "connected":
             unique_plugins.add("zoho")

        for agent in agents:
            # Check if plugin_config exists and is a dictionary
            config = agent.plugin_config or {}
            
            # Logic A: Extract from explicit 'plugin_id' key if you use it
            if "plugin_id" in config:
                unique_plugins.add(config["plugin_id"])
            
            # Logic B: Extract based on top-level keys in the config
            # Restoration of Agent-Level checks as requested
            if config.get("google"): 
                unique_plugins.add("calendar")
                
            if config.get("zoho_crm", {}).get("enabled"):
                unique_plugins.add("zoho")

            for key in config.keys():
                if key in ["n8n", "slack"]:
                    unique_plugins.add(key)

        return jsonify({
            "configured_plugins": sorted(list(unique_plugins))
        }), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@app.route("/api/user/<user_id>/agents/plugins", methods=["GET"])
@token_required
def get_all_agents_plugins(user_id):
    """
    Get all plugin IDs used by each agent belonging to a specific user.
    Returns a mapping of agent_id to a list of its active plugins.
    """
    db = get_db_session()
    try:
        # 1. Fetch all agents for this specific user
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        
        result = {}
        
        for agent in agents:
            # Initialize an empty list of plugins for this agent
            agent_plugins = []
            
            # Access the plugin_config JSON field
            config = agent.plugin_config or {}
            
            # Extract plugin_id if it exists in the config
            # (In your configuration_update_google_plugin route, you set "plugin_id": "calendar")
            p_id = config.get("plugin_id")
            if p_id:
                agent_plugins.append(p_id)
            
            # Optional: If you use nested keys like "google", "n8n", or "slack" 
            # without an explicit plugin_id field, you can check for them here:
            if "google" in config and config["google"].get("enabled"):
                if "calendar" not in agent_plugins:
                    agent_plugins.append("calendar")

            if "zoho_crm" in config and config["zoho_crm"].get("enabled"):
                if "zoho" not in agent_plugins:
                    agent_plugins.append("zoho")
            
            # Add to result dictionary using agent_id as key
            result[str(agent.id)] = agent_plugins

        return jsonify(result), 200

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@app.route("/api/plugins/google/configration", methods=["GET"])
@token_required
def get_configration_google_plugin():
    """Get Google Plugin Configuration using user_id (Global + Agent Status)"""
    user_id = request.args.get('user_id')
    
    if not user_id:
         return jsonify({"error": "Missing query parameter. Provide 'user_id'"}), 400
         
    db = get_db_session()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
             return jsonify({"error": "User not found"}), 404
             
        # 1. Get Global Config
        user_config = user.config or {}
        google_config = user_config.get("google", {})
        
        # 2. Get Agent Statuses
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        agent_list = []
        enabled_agent_ids = []
        checked_agents_count = 0
        
        for agent in agents:
            agent_conf = agent.plugin_config or {}
            is_enabled = agent_conf.get("google", {}).get("enabled", False)
            if is_enabled:
                checked_agents_count += 1
                enabled_agent_ids.append(agent.id)
            
            agent_list.append({
                "agent_id": agent.id,
                "agent_name": agent.name,
                "is_enabled": is_enabled
            })
            
        return jsonify({
            "user_id": user.id,
            "availability": google_config.get("availability"),
            #"working_hours": google_config.get("working_hours"),
            "has_credentials": True if google_config.get("credentials") else False,
            "agent_ids": enabled_agent_ids,
            #"agents": agent_list,
            "checked_count": checked_agents_count
        })

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()

@app.route("/api/google/auth-url", methods=["GET"])
@token_required
def get_google_auth_url_get():
    """Generate Google OAuth URL"""
    try:
        credentials_path = os.path.join(os.path.dirname(__file__), 'plugins', 'credentials.json')
        if not os.path.exists(credentials_path):
            return jsonify({"error": "Server is missing plugins/credentials.json"}), 500

        SCOPES = ['https://www.googleapis.com/auth/calendar']
        
        # Read file to get redirect_uri if needed, or just let Flow handle it
        flow = Flow.from_client_secrets_file(
            credentials_path,
            scopes=SCOPES,
            redirect_uri='http://localhost:3000' # Default dev redirect
        )
        
        # Override redirect_uri if in query params
        redirect_uri = request.args.get('redirect_uri')
        if redirect_uri:
            flow.redirect_uri = redirect_uri
            
        auth_url, _ = flow.authorization_url(prompt='consent', access_type='offline')
        
        return jsonify({
            "url": auth_url
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500



@app.route("/api/google/exchange-code", methods=["POST"])
@token_required
def exchange_google_code():
    """Exchange Authorization Code for Tokens and Save to User's Agents"""
    try:
        data = request.json
        code = data.get("code")
        user_id = data.get("user_id")
        
        # Handle if user_id is sent as a list ["uuid"]
        if isinstance(user_id, list) and len(user_id) > 0:
            user_id = user_id[0]
            
        redirect_uri = data.get("redirect_uri", "http://localhost:3000")
        
        if not code or not user_id:
            return jsonify({"error": "Missing 'code' or 'user_id'"}), 400
            
        credentials_path = os.path.join(os.path.dirname(__file__), 'plugins', 'credentials.json')
        if not os.path.exists(credentials_path):
             return jsonify({"error": "Server missing credentials.json"}), 500

        SCOPES = ['https://www.googleapis.com/auth/calendar']
        
        # 1. Exchange Code
        flow = Flow.from_client_secrets_file(
            credentials_path,
            scopes=SCOPES,
            redirect_uri=redirect_uri
        )
        
        flow.fetch_token(code=code)
        creds = flow.credentials
        
        # 2. Extract Keys
        credentials_data = {
            "token": creds.token,
            "refresh_token": creds.refresh_token,
            "token_uri": creds.token_uri,
            "client_id": creds.client_id,
            "client_secret": creds.client_secret,
            "scopes": creds.scopes
        }
        # 3. Save to User Global Config
        db = get_db_session()
        try:
            user = db.query(User).filter(User.id == user_id).first()
            if not user:
                 return jsonify({"error": "User not found"}), 404
                 
            current_config = user.config or {}
            if not isinstance(current_config, dict):
                current_config = {}
                
            if "google" not in current_config:
                current_config["google"] = {}
                
            current_config["google"]["credentials"] = credentials_data
            
            user.config = current_config
            flag_modified(user, "config")
            
            db.commit()
            return jsonify({
                "message": "Google Calendar connected successfully to User Account", 
                "user_id": user.id
            })
            
        except Exception as e:
            db.rollback()
            raise e
        finally:
            db.close()
            
    except Exception as e:
        return jsonify({"error": f"Exchange failed: {str(e)}"}), 500

@app.route("/api/agents/<agent_id>/plugins/google", methods=["GET"])
@token_required
def get_google_plugin(agent_id):
    """Get Google Calendar plugin configuration status"""
    db = get_db_session()
    try:
        agent = get_or_404(Agent, agent_id, db)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404

        config = agent.plugin_config or {}
        google_config = config.get("google", {})
        return jsonify({
            "enabled": "credentials" in google_config,
            "working_hours": google_config.get("working_hours")
        })
    finally:
        db.close()



# ============================================================================
# CONTACT ENDPOINTS
# ============================================================================

@app.route("/api/contact-lists/<list_id>/contacts", methods=["GET"])
@token_required
def list_contacts(list_id):
    """List all contacts in a contact list"""
    db = get_db_session()
    try:
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 20, type=int)
        
        query = db.query(Contact).filter_by(list_id=list_id)
        result = paginate(query, page, per_page)
        
        items = [{
            "id": contact.id,
            "name": contact.name,
            "phone": contact.phone,
            "email": contact.email,
            "company": contact.company,
            "tags": contact.tags,
            "custom_fields": contact.custom_fields
        } for contact in result["items"]]
        
        return jsonify({
            **result,
            "items": items
        })
    finally:
        db.close()


@app.route("/api/contacts", methods=["POST"])
@token_required
def create_contact():
    """Create a new contact"""
    db = get_db_session()
    try:
        data = request.json
        contact = Contact(
            list_id=data["list_id"],
            name=data["name"],
            phone=data["phone"],
            email=data.get("email"),
            company=data.get("company"),
            tags=data.get("tags", []),
            custom_fields=data.get("custom_fields", {})
        )
        db.add(contact)
        db.commit()
        db.refresh(contact)
        
        return jsonify({
            "id": contact.id,
            "name": contact.name,
            "phone": contact.phone
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/contacts/<contact_id>", methods=["PUT"])
@token_required
def update_contact(contact_id):
    """Update contact"""
    db = get_db_session()
    try:
        contact = get_or_404(Contact, contact_id, db)
        if not contact:
            return jsonify({"error": "Contact not found"}), 404
        
        data = request.json
        contact.name = data.get("name", contact.name)
        contact.phone = data.get("phone", contact.phone)
        contact.email = data.get("email", contact.email)
        contact.company = data.get("company", contact.company)
        contact.tags = data.get("tags", contact.tags)
        contact.custom_fields = data.get("custom_fields", contact.custom_fields)
        contact.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({"message": "Contact updated successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()
        
        
@app.route("/api/contacts/<contact_id>", methods=["DELETE"])
@token_required
def delete_contact(contact_id):
    """Delete contact"""
    db = get_db_session()
    try:
        contact = get_or_404(Contact, contact_id, db)
        if not contact:
            return jsonify({"error": "Contact not found"}), 404
            
        db.delete(contact)
        db.commit()
        
        return jsonify({"message": "Contact deleted successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/contacts/upload", methods=["POST"])
@token_required
def upload_contacts():
    """Upload contacts from CSV file"""
    db = get_db_session()
    try:
        if 'file' not in request.files:
            return jsonify({"error": "No file part"}), 400
            
        file = request.files['file']
        list_id = request.form.get('list_id')
        
        if not list_id:
            return jsonify({"error": "List ID is required"}), 400
            
        if file.filename == '':
            return jsonify({"error": "No selected file"}), 400
            
        if not file.filename.endswith('.csv'):
            return jsonify({"error": "Only CSV files are allowed"}), 400
            
        # Parse CSV
      
        
        stream = io.StringIO(file.stream.read().decode("utf-8-sig"), newline=None)
        csv_input = csv.DictReader(stream)
        
        contacts = []
        count = 0
        
        for row in csv_input:
            # Basic validation
            if not row.get("name") or not row.get("phone"):
                continue
                
            contact = Contact(
                list_id=list_id,
                name=row["name"],
                phone=row["phone"],
                email=row.get("email"),
                company=row.get("company"),
                tags=row.get("tags", "").split(",") if row.get("tags") else [],
                # Store other columns as custom fields
                custom_fields={k: v for k, v in row.items() if k not in ["name", "phone", "email", "company", "tags"]}
            )
            contacts.append(contact)
            count += 1
            
        db.bulk_save_objects(contacts)
        db.commit()
        
        return jsonify({
            "message": f"{count} contacts uploaded successfully"
        }), 201
        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()



@app.route("/api/contacts/bulk", methods=["POST"])
@token_required
def bulk_create_contacts():
    """Bulk create contacts from JSON array"""
    db = get_db_session()
    try:
        data = request.json
        list_id = data["list_id"]
        contacts_data = data["contacts"]  # Array of contact objects
        
        contacts = []
        for contact_data in contacts_data:
            contact = Contact(
                list_id=list_id,
                name=contact_data["name"],
                phone=contact_data["phone"],
                email=contact_data.get("email"),
                company=contact_data.get("company"),
                tags=contact_data.get("tags", []),
                custom_fields=contact_data.get("custom_fields", {})
            )
            contacts.append(contact)
        
        db.bulk_save_objects(contacts)
        db.commit()
        
        return jsonify({
            "message": f"{len(contacts)} contacts created successfully"
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ============================================================================
# CAMPAIGN ENDPOINTS
# ============================================================================

@app.route("/api/users/<user_id>/campaigns", methods=["GET"])
@token_required
def list_campaigns(user_id):
    """List all campaigns for a user"""
    db = get_db_session()
    try:
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 20, type=int)
        
        query = db.query(Campaign).filter_by(user_id=user_id).options(
        joinedload(Campaign.agent)).order_by(desc(Campaign.created_at))

        result = paginate(query, page, per_page)
        
        items = []
        for campaign in result["items"]:
            agent_name = campaign.agent.name if campaign.agent else "N/A"
            
            items.append({
                "id": campaign.id,
                "name": campaign.name,
                "status": campaign.status.value,
                "agent_id": campaign.agent_id,
                # NEW: Agent Name is now readily available without a new database hit
                "agent_name": agent_name, 
                "contact_list_id": campaign.contact_list_id,
                "schedule_time": campaign.schedule_time.isoformat() if campaign.schedule_time else None,
                "is_instant": campaign.is_instant,
                "created_at": campaign.created_at.isoformat()
            })
        
        return jsonify({
            **result,
            "items": items
        })
    finally:
        db.close()


@app.route("/api/campaigns", methods=["POST"])
@token_required
def create_campaign():
    """Create a new campaign"""
    db = get_db_session()
    try:
        data = request.json
        
        # Check Agent for Zoho Configuration
        agent_id = data.get("agent_id")
        user_id = data.get("user_id")
        
        if agent_id and user_id:
            agent = db.query(Agent).get(agent_id)
            user = db.query(User).get(user_id)
            
            if agent and user:
                plugin_config = agent.plugin_config or {}
                zoho_config = plugin_config.get("zoho_crm", {})
                
                print(f"DEBUG: Agent {agent.name}, Zoho Enabled: {zoho_config.get('enabled')}")
                print(f"DEBUG: Optional Fields: {zoho_config.get('optional_fields')}")
                print(f"DEBUG: User Call Recording: {user.call_recording}")

                # Check if Zoho is enabled and has optional fields
                if zoho_config.get("enabled"):
                     optional_fields = zoho_config.get("optional_fields", [])
                     if optional_fields and any(optional_fields):
                         # If Call Recording is NOT enabled for user -> ERROR
                         if not user.call_recording:
                             print("DEBUG: VALIDATION FAILED - RETURN 400")
                             return jsonify({
                                 "id": None, 
                                 "name": data.get("name"),
                                 "status": "failed",
                                 "message": "Call recording not Enabled."
                             }), 400

        campaign = Campaign(
            user_id=data["user_id"],
            name=data["name"],
            status=CampaignStatus.DRAFT,
            agent_id=data["agent_id"],
            contact_list_id=data["contact_list_id"],
            schedule_time=datetime.fromisoformat(data["schedule_time"]) if data.get("schedule_time") else None,
            is_instant=data.get("is_instant", False),
            max_concurrent_calls=data.get("max_concurrent_calls", 5),
            max_retries=data.get("max_retries", 3)
        )
        db.add(campaign)
        db.commit()
        db.refresh(campaign)
        
        return jsonify({
            "id": campaign.id,
            "name": campaign.name,
            "status": campaign.status.value
        }), 201
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/campaigns/<campaign_id>", methods=["GET"])
@token_required
def get_campaign(campaign_id):
    """Get campaign by ID"""
    db = get_db_session()
    try:
        campaign = get_or_404(Campaign, campaign_id, db)
        if not campaign:
            return jsonify({"error": "Campaign not found"}), 404
        
        return jsonify({
            "id": campaign.id,
            "name": campaign.name,
            "status": campaign.status.value,
            "agent_id": campaign.agent_id,
            "contact_list_id": campaign.contact_list_id,
            "schedule_time": campaign.schedule_time.isoformat() if campaign.schedule_time else None,
            "is_instant": campaign.is_instant,
            "max_concurrent_calls": campaign.max_concurrent_calls,
            "max_retries": campaign.max_retries,
            "created_at": campaign.created_at.isoformat()
        })
    finally:
        db.close()


@app.route("/api/campaigns/<campaign_id>/status", methods=["PUT"])
@token_required
def update_campaign_status(campaign_id):
    """Update campaign status (start, pause, resume, stop)"""
    db = get_db_session()
    try:
        campaign = get_or_404(Campaign, campaign_id, db)
        if not campaign:
            return jsonify({"error": "Campaign not found"}), 404
        
        data = request.json
        new_status = data["status"]
        
        campaign.status = CampaignStatus(new_status)
        campaign.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({
            "message": f"Campaign status updated to {new_status}"
        })
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()
        
@app.route("/api/campaigns/<campaign_id>", methods=["PUT"])
@token_required
def update_campaign(campaign_id):
    """Update campaign details"""
    db = get_db_session()
    try:
        campaign = get_or_404(Campaign, campaign_id, db)
        if not campaign:
            return jsonify({"error": "Campaign not found"}), 404
        
        data = request.json
        
        # Validation for Call Recording if Agent is changed or exists
        new_agent_id = data.get("agent_id")
        if new_agent_id:
            agent = db.query(Agent).get(new_agent_id)
            user = campaign.user # Get user from existing campaign
            
            if agent and user:
                 plugin_config = agent.plugin_config or {}
                 zoho_config = plugin_config.get("zoho_crm", {})
                 
                 if zoho_config.get("enabled"):
                     optional_fields = zoho_config.get("optional_fields", [])
                     if optional_fields and any(optional_fields):
                         if not user.call_recording:
                             return jsonify({
                                 "id": campaign.id,
                                 "name": campaign.name,
                                 "status": campaign.status.value,
                                 "message": "Call recording not Enabled."
                             }), 400

        campaign.name = data.get("name", campaign.name)
        campaign.agent_id = data.get("agent_id", campaign.agent_id)
        campaign.contact_list_id = data.get("contact_list_id", campaign.contact_list_id)
        
        if data.get("schedule_time"):
            campaign.schedule_time = datetime.fromisoformat(data["schedule_time"])
            
        campaign.is_instant = data.get("is_instant", campaign.is_instant)
        campaign.max_concurrent_calls = data.get("max_concurrent_calls", campaign.max_concurrent_calls)
        campaign.max_retries = data.get("max_retries", campaign.max_retries)
        campaign.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({"message": "Campaign updated successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


@app.route("/api/campaigns/<campaign_id>", methods=["DELETE"])
@token_required
def delete_campaign(campaign_id):
    """Delete campaign"""
    db = get_db_session()
    try:
        campaign = get_or_404(Campaign, campaign_id, db)
        if not campaign:
            return jsonify({"error": "Campaign not found"}), 404
            
        db.delete(campaign)
        db.commit()
        
        return jsonify({"message": "Campaign deleted successfully"})
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()




# ============================================================================
# CALL LOG ENDPOINTS
# ============================================================================


@app.route("/api/users/<user_id>/calls", methods=["GET"])
@token_required
def list_user_calls(user_id):
    db = get_db_session()
    try:
        # ✅ SAME pagination style
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 20, type=int)

        # 🔹 Get campaigns
        campaigns = (
            db.query(Campaign)
            .filter_by(user_id=user_id)
            .options(joinedload(Campaign.agent))
            .all()
        )
        campaign_ids = [c.id for c in campaigns]

        # 🔹 Base query
        query = (
            db.query(CallLog)
            .filter(CallLog.campaign_id.in_(campaign_ids))
            .options(
                joinedload(CallLog.contact),
                joinedload(CallLog.campaign).joinedload(Campaign.agent)
            )
            .order_by(CallLog.created_at.desc())
        )

        # ✅ SAME paginate helper
        result = paginate(query, page, per_page)

        campaign_logs_map = {cid: [] for cid in campaign_ids}

        for call in result["items"]:
            recording_url = (
                f"{Config.BASE_URL}{call.recording_url}"
                if call.recording_url else None
            )

            campaign_logs_map[call.campaign_id].append({
                "id": call.id,
                "campaign_id": call.campaign_id,
                "campaign_name": call.campaign.name if call.campaign else "N/A",
                "contact_id": call.contact_id,
                "contact_name": call.contact.name if call.contact else "N/A",
                "contact_number": call.contact.phone if call.contact else "N/A",
                "agent_name": (
                    call.campaign.agent.name
                    if call.campaign and call.campaign.agent else "N/A"
                ),
                "status": call.status.value,
                "call_status": call.outcome, # Added as requested
                "direction": call.direction.value,
                "duration_seconds": call.duration_seconds,
                "cost": call.cost,
                "sentiment": call.sentiment.value if call.sentiment else None,
                "transcript": call.transcript,
                "recording_url": recording_url,
                "created_at": call.created_at.isoformat()
            })

        logs = [campaign_logs_map[c.id] for c in campaigns]

        return jsonify({
            **result,          # 👈 SAME pagination response
            "items": logs      # 👈 items override (same as campaigns API)
        })

    finally:
        db.close()


@app.route("/api/campaigns/<campaign_id>/calls", methods=["GET"])
@token_required
def list_campaign_calls(campaign_id):
    """List all calls for a campaign"""
    db = get_db_session()
    try:
        page = request.args.get("page", 1, type=int)
        per_page = request.args.get("per_page", 20, type=int)
        
        query = db.query(CallLog).filter_by(campaign_id=campaign_id).order_by(desc(CallLog.created_at))
        result = paginate(query, page, per_page)
        
        items = [{
            "id": call.id,
            "contact_id": call.contact_id,
            "status": call.status.value,
            "direction": call.direction.value,
            "duration_seconds": call.duration_seconds,
            "cost": call.cost,
            "sentiment": call.sentiment.value if call.sentiment else None,
            "created_at": call.created_at.isoformat()
        } for call in result["items"]]
        
        return jsonify({
            **result,
            "items": items
        })
    finally:
        db.close()


@app.route("/api/calls/<call_id>", methods=["GET"])
@token_required
def get_call_details(call_id):
    """Get detailed call information including transcript"""
    db = get_db_session()
    try:
        call = get_or_404(CallLog, call_id, db)
        if not call:
            return jsonify({"error": "Call not found"}), 404
        
        return jsonify({
            "id": call.id,
            "campaign_id": call.campaign_id,
            "agent_id": call.agent_id,
            "contact_id": call.contact_id,
            "direction": call.direction.value,
            "status": call.status.value,
            "duration_seconds": call.duration_seconds,
            "cost": call.cost,
            "sentiment": call.sentiment.value if call.sentiment else None,
            "recording_url": call.recording_url,
            "transcript": call.transcript,
            "created_at": call.created_at.isoformat()
        })
    finally:
        db.close()
        
        
@app.route("/api/calls/<call_id>", methods=["PUT"])
@token_required
def update_call_log(call_id):
    """Update call log (status, duration, cost, recording)"""
    db = get_db_session()
    try:
        call = get_or_404(CallLog, call_id, db)
        if not call:
            return jsonify({"error": "Call not found"}), 404
        
        data = request.json
        
        # Update status
        if "status" in data:
            call.status = CallStatus(data["status"])
            
        # Update duration and calculate cost
        if "duration_seconds" in data:
            duration = int(data["duration_seconds"])
            call.duration_seconds = duration
            
            # Cost calculation: $0.10 per minute (pro-rated)
            # Formula: (duration / 60) * 0.10
            cost = (duration / 60) * 0.10
            call.cost = round(cost, 4)
            
        # Update other fields
        call.sentiment = CallSentiment(data["sentiment"]) if data.get("sentiment") else call.sentiment
        call.recording_url = data.get("recording_url", call.recording_url)
        call.transcript = data.get("transcript", call.transcript)
        call.updated_at = datetime.utcnow()
        
        db.commit()
        
        return jsonify({
            "message": "Call log updated successfully",
            "cost": call.cost,
            "duration": call.duration_seconds
        })
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()



# ============================================================================
# DISPATCH CALL ENDPOINT (Integration with agent.py)
# ============================================================================

@app.route("/api/calls/dispatch", methods=["POST"])
@token_required
def dispatch_call():
    """
    Dispatch a call to LiveKit agent with dynamic metadata.
    This endpoint creates the job metadata that agent.py will consume.
    """
    db = get_db_session()
    try:
        data = request.json
        
        # Fetch agent, contact, and campaign from database
        agent = get_or_404(Agent, data["agent_id"], db)
        contact = get_or_404(Contact, data["contact_id"], db)
        campaign = get_or_404(Campaign, data.get("campaign_id"), db) if data.get("campaign_id") else None
        
        if not agent or not contact:
            return jsonify({"error": "Agent or Contact not found"}), 404
        
        # Use shared CallService to dispatch
        result = CallService.initiate_call(
            db=db,
            agent=agent,
            contact=contact,
            campaign=campaign,
            transfer_to=data.get("transfer_to")
        )
        
        return jsonify(result), 201
        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 400
    finally:
        db.close()


# ============================================================================
# DASHBOARD ANALYTICS ENDPOINTS
# ============================================================================

@app.route("/api/dashboard/metrics", methods=["GET"])
@token_required
def get_dashboard_metrics():
    """Get dashboard metrics (calls today, total hours, etc.)"""
    db = get_db_session()
    try:
        user_id = request.args.get("user_id")
        
        # Get today's date
        today = datetime.utcnow().date()
        
        # Calls today - Using Agent JOIN for consistency
        calls_today = db.query(CallLog).join(Agent).filter(
            Agent.user_id == user_id,
            CallLog.created_at >= today
        ).count()
        
        # Total call hours - Using Agent JOIN for consistency
        total_seconds = db.query(CallLog).join(Agent).filter(
            Agent.user_id == user_id
        ).with_entities(CallLog.duration_seconds).all()
        total_hours = sum([s[0] for s in total_seconds]) / 3600
        
        # Active campaigns
        active_campaigns = db.query(Campaign).filter(
            Campaign.user_id == user_id,
            Campaign.status == CampaignStatus.IN_PROGRESS
        ).count()
        
        # Active agents
        active_agents = db.query(Agent).filter(
            Agent.user_id == user_id,
            Agent.status == AgentStatus.ACTIVE
        ).count()
        
        # Total cost - Using Agent JOIN for consistency with billing API
        total_cost = db.query(CallLog).join(Agent).filter(
            Agent.user_id == user_id
        ).with_entities(CallLog.cost).all()
        total_cost_sum = sum([c[0] for c in total_cost])
        
        # Success rate - Using Agent JOIN for consistency
        completed_calls = db.query(CallLog).join(Agent).filter(
            Agent.user_id == user_id,
            CallLog.status == CallStatus.COMPLETED
        ).count()
        total_calls = db.query(CallLog).join(Agent).filter(
            Agent.user_id == user_id
        ).count()
        success_rate = (completed_calls / total_calls * 100) if total_calls > 0 else 0
        
        return jsonify({
            "calls_today": calls_today,
            "total_call_hours": round(total_hours, 2),
            "active_campaigns": active_campaigns,
            "active_agents": active_agents,
            "total_cost": round(total_cost_sum, 2),
            "success_rate": round(success_rate, 2)
        })
    finally:
        db.close()


@app.route("/api/dashboard/calls-over-time", methods=["GET"])
@token_required
def get_calls_over_time():
    """Get calls over time (hourly for last 24 hours)"""
    db = get_db_session()
    try:
        user_id = request.args.get("user_id")
      
        # Get last 24 hours
        now = datetime.utcnow()
        start_time = now - timedelta(hours=24)
        
        # Query calls grouped by hour
        calls_by_hour = db.query(
            func.date_trunc('hour', CallLog.created_at).label('hour'),
            func.count(CallLog.id).label('count')
        ).join(Campaign).filter(
            Campaign.user_id == user_id,
            CallLog.created_at >= start_time
        ).group_by('hour').order_by('hour').all()
        
        # Format data for line graph
        data = []
        for hour, count in calls_by_hour:
            data.append({
                "time": hour.isoformat(),
                "calls": count
            })
        
        return jsonify({
            "data": data,
            "start_time": start_time.isoformat(),
            "end_time": now.isoformat()
        })
    finally:
        db.close()


@app.route("/api/dashboard/call-outcomes", methods=["GET"])
@token_required
def get_call_outcomes():
    """Get call outcomes distribution (for pie chart)"""
    db = get_db_session()
    try:
        user_id = request.args.get("user_id")
        
        # Query calls grouped by status
        outcomes = db.query(
            CallLog.status,
            func.count(CallLog.id).label('count')
        ).join(Campaign).filter(
            Campaign.user_id == user_id
        ).group_by(CallLog.status).all()
        
        # Format data for pie chart
        data = []
        total = sum([count for _, count in outcomes])
        
        for status, count in outcomes:
            percentage = (count / total * 100) if total > 0 else 0
            data.append({
                "status": status.value,
                "count": count,
                "percentage": round(percentage, 2)
            })
        
        return jsonify({
            "data": data,
            "total_calls": total
        })
    finally:
        db.close()


@app.route("/api/dashboard/agent-performance", methods=["GET"])
@token_required
def get_agent_performance():
    """Get agent performance metrics (for bar chart)"""
    db = get_db_session()
    try:
        user_id = request.args.get("user_id")
        
        # Query performance by agent
        performance = db.query(
            Agent.name,
            func.count(CallLog.id).label('total_calls'),
            func.sum(CallLog.duration_seconds).label('total_duration'),
            func.count(
                func.nullif(CallLog.status != CallStatus.COMPLETED, True)
            ).label('completed_calls')
        ).join(CallLog, Agent.id == CallLog.agent_id).filter(
            Agent.user_id == user_id
        ).group_by(Agent.id, Agent.name).all()
        
        # Format data for bar chart
        data = []
        for agent_name, total_calls, total_duration, completed_calls in performance:
            success_rate = (completed_calls / total_calls * 100) if total_calls > 0 else 0
            avg_duration = (total_duration / total_calls) if total_calls > 0 else 0
            
            data.append({
                "agent_name": agent_name,
                "total_calls": total_calls,
                "completed_calls": completed_calls or 0,
                "success_rate": round(success_rate, 2),
                "avg_duration_seconds": round(avg_duration, 2),
                "total_duration_hours": round((total_duration or 0) / 3600, 2)
            })
        
        return jsonify({"data": data})
    finally:
        db.close()


@app.route("/api/reports/scheduled-events", methods=["GET"])
@token_required
def get_scheduled_events_report():
    """Get events scheduled by agents, grouped by agent_id"""
    db = get_db_session()
    try:
        user_id = request.args.get("user_id")
        agent_id = request.args.get("agent_id")
        
        query = db.query(ScheduledEvent).join(Agent)
        if user_id:
            query = query.filter(Agent.user_id == user_id)
        
        if agent_id:
            query = query.filter(ScheduledEvent.agent_id == agent_id)
            
        events = query.all()
        
        # Group by agent_id
        result = {}
        for event in events:
            if event.agent_id not in result:
                result[event.agent_id] = []
            
            result[event.agent_id].append({
                "event_name": event.event_name,
                "dateandtime": event.start_time.isoformat(),
                "recipients": ", ".join(event.attendees) if event.attendees else "",
                "link": event.google_event_link
            })
            
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()




# ============================================================================
# DOCUMENTS (RAG IMPLEMENTATION)
# ============================================================================




@app.route("/api/documents/upload", methods=["POST"])
@token_required 
def upload_documents():
    """
    Upload documents for an agent.
    - Saves metadata to DB immediately.
    - Triggers background task for Cloudinary/Qdrant processing.
    """
    db = get_db_session()
    try:
        # 1. Request Data
        agent_id = request.form.get("agent_id")
        description = request.form.get("description", "No description provided")
        
        # 2. Validation
        if not agent_id:
            return jsonify({"status": "error", "error": "agent_id is required"}), 400
            
        if 'files' not in request.files:
            return jsonify({"status": "error", "error": "No files part in request"}), 400
            
        files = request.files.getlist('files')
        
        if not files or files[0].filename == '':
            return jsonify({"status": "error", "error": "No files selected"}), 400

        # Validate Agent exists
        agent = db.query(Agent).filter_by(id=agent_id).first()
        if not agent:
             return jsonify({"status": "error", "error": "Agent not found"}), 404

        uploaded_results = []
        
        # Ensure upload directory exists
        upload_folder = os.path.join(os.getcwd(), "temp_uploads")
        os.makedirs(upload_folder, exist_ok=True)

        for file in files:
            if file:
                filename = secure_filename(file.filename)
                temp_path = os.path.join(upload_folder, f"{uuid.uuid4()}_{filename}")
                
                # Save locally temporarily
                file.save(temp_path)
                
                # Create DB Record (initial state)
                new_doc = AgentDocument(
                    agent_id=agent_id,
                    filename=filename,
                    cloudinary_url="processing...", # Placeholder
                    cloudinary_public_id="processing...", # Placeholder
                    description=description
                )
                db.add(new_doc)
                db.flush() # Get ID
                
                # Start Background Thread
                thread = threading.Thread(
                    target=background_ingest,
                    args=(temp_path, filename, agent_id, new_doc.id)
                )
                thread.start()

                uploaded_results.append({
                    "id": new_doc.id,
                    "original_name": filename,
                    "status": "processing",
                    "info": "Upload started in background"
                })

        db.commit()

        # Final Response using Key-Value format requested by user
        return jsonify({
            "status": "success",
            "message": f"{len(uploaded_results)} files queue for upload",
            "agent_id": agent_id,
            "meta_description": description,
            "data": uploaded_results
        }), 201

    except Exception as e:
        db.rollback()
        print(f"Error in upload: {e}")
        return jsonify({"error": "Server error during upload", "details": str(e)}), 500
    finally:
        db.close()


@app.route("/api/documents/<agent_id>", methods=["GET"])
@token_required
def get_documents(agent_id):
    """
    Get all documents for a specific agent.
    """
    db = get_db_session()
    try:
        documents = db.query(AgentDocument).filter_by(agent_id=agent_id).all()
        
        data = []
        for doc in documents:
            data.append({
                "id": doc.id,
                "agent_id": doc.agent_id,
                "filename": doc.filename,
                "description": doc.description,
                "file_url": doc.cloudinary_url,
                "created_at": doc.created_at.isoformat()
            })
            
        return jsonify({
            "status": "success",
            "message": f"Documents fetched successfully",
            "data": data 
        }), 200
        
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/documents/agent/<agent_id>", methods=["DELETE"])
@token_required 
def delete_agent_documents(agent_id):
    """
    Deletes all documents for an agent from:
    1. Cloudinary
    2. Qdrant
    3. Database
    And disables rag_tool on Agent.
    """
    db = get_db_session()
    try:
        if not agent_id:
            return jsonify({"status": "error", "message": "agent_id is required"}), 400

        # 1. Fetch Docs
        docs = db.query(AgentDocument).filter_by(agent_id=agent_id).all()
        
        # 2. Delete from Cloudinary (Async wrapper in sync context)
        # Note: Ideally we should use background task here too if many files, 
        # but usually it's fast enough or we just fire and forget.
        # For robustness, we'll do it in a background thread or just await logic if we were async.
        # Since this is sync Flask, we'll loop.
        
        def delete_worker(docs_to_delete, a_id):
            print(f"🗑️ Starting background deletion for Agent {a_id}")
            async def run_deletes():
                # Qdrant Delete
                await delete_agent_vectors(a_id)
                # Cloudinary Delete
                for d in docs_to_delete:
                    if d.cloudinary_public_id and d.cloudinary_public_id != "processing...":
                        await delete_from_cloudinary(d.cloudinary_public_id)
            asyncio.run(run_deletes())
            print(f"✅ Background deletion complete for Agent {a_id}")

        # Start background cleanup
        # We need to detach objects from session before passing to thread if we were using them,
        # but we just need IDs. However, we're passing the objects for public_id.
        # Let's extract what we need.
        docs_data = [{"cloudinary_public_id": d.cloudinary_public_id} for d in docs]
        
        # Helper class to mimic object for the worker
        class DocMock:
            def __init__(self, pid): self.cloudinary_public_id = pid
        
        mock_docs = [DocMock(d["cloudinary_public_id"]) for d in docs_data]
        
        thread = threading.Thread(target=delete_worker, args=(mock_docs, agent_id))
        thread.start()

        # 3. Delete from DB
        db.query(AgentDocument).filter_by(agent_id=agent_id).delete()
        
        # 4. Disable RAG Tool
        agent = db.query(Agent).filter_by(id=agent_id).first()
        if agent:
            agent.rag_tool = False
            
        db.commit()

        return jsonify({
            "status": "success",
            "message": f"All documents for agent {agent_id} are being deleted in background.",
            "agent_id": agent_id,
            "rag_tool": False 
        }), 200

    except Exception as e:
        db.rollback()
        print(f"Error in delete: {e}")
        return jsonify({
            "status": "error", 
            "message": "Server error",
            "details": str(e)
        }), 500
    finally:
        db.close()



@app.route("/api/documents/upload", methods=["PUT"]) 
@token_required 
def update_documents():
    """
    Smart Sync (Replace) Strategy:
    1. Identify incoming filenames.
    2. Delete agent documents that are NOT in the incoming list (DB, Cloudinary, Qdrant).
    3. Upload/Overwrite new files.
    """
    db = get_db_session()
    try:
        # 1. Request Data
        agent_id = request.form.get("agent_id")
        description = request.form.get("description", "Updated via Sync")
        
        if not agent_id:
            return jsonify({"status": "error", "error": "agent_id is required"}), 400

        # Validate Agent
        agent = db.query(Agent).filter_by(id=agent_id).first()
        if not agent:
             return jsonify({"status": "error", "error": "Agent not found"}), 404
             
        # 2. Identify Incoming Files
        if 'files' not in request.files:
             incoming_files = []
        else:
             incoming_files = request.files.getlist('files')
        
        
        # Filter out empty files if any
        valid_incoming_files = [f for f in incoming_files if f.filename != '']
        incoming_filenames = [secure_filename(f.filename) for f in valid_incoming_files]
        existing_files = request.form.get("existing_files")
        if existing_files:
            existing_files = ast.literal_eval(existing_files)
            incoming_filenames = incoming_filenames + existing_files
        
        # 3. Identify Existing Docs
        existing_docs = db.query(AgentDocument).filter_by(agent_id=agent_id).all()
        existing_map = {doc.filename: doc for doc in existing_docs}
        # Updating descriptions of all existing records now.
        for doc in existing_map.values():
            doc.description = description
        db.commit()
        print("Records Descriptions successfully updated.")
        
        # 4. Calculate Diff
        # Files to DELETE: Present in DB but NOT in incoming request
        files_to_delete = [doc for filename, doc in existing_map.items() if filename not in incoming_filenames]
        
        # 5. Process Deletions (Sync or Background?)
        # For precision, we'll do deletions in background too, or blocking if critical.
        # Let's do a background sync manager.
        
        sync_results = {
            "deleted": [d.filename for d in files_to_delete],
            "added_or_updated": incoming_filenames
        }
        
        # Helper for background sync
        def background_sync(a_id, deletions, files_to_process, up_folder, desc):
            # A. Execute Deletions
            print(f"🔄 [Sync] Starting deletions for Agent {a_id}...")
            # We need a new DB session for thread
            with app.app_context():
                async def run_deletes():
                    for d in deletions:
                        # Cloudinary
                        if d.cloudinary_public_id and d.cloudinary_public_id != "processing...":
                            await delete_from_cloudinary(d.cloudinary_public_id)
                        # Qdrant (Specific File Vectors)
                        if d.cloudinary_url:
                            await delete_specific_file_vectors(a_id, d.cloudinary_url)
                
                asyncio.run(run_deletes())
                
                # DB Deletion
                db_thread = get_db_session()
                try:
                    # Re-fetch to attach to session
                    for d_obj in deletions:
                        to_del = db_thread.query(AgentDocument).filter_by(id=d_obj.id).first()
                        if to_del:
                            db_thread.delete(to_del)
                    db_thread.commit()
                finally:
                    db_thread.close()
            
            print(f"✅ [Sync] Deletions complete. Starting Uploads...")

            # B. Execute Uploads (using existing background_ingest logic per file)
            # We can't call background_ingest directly effectively because it spawns its own DB session usually?
            # Actually background_ingest is designed to be self-contained. 
            # But we have the files saved on disk now.
            
            for file_name, file_path, doc_id in files_to_process:
                # We reuse the logic: upload -> ingest -> update DB
                # Just call the function directly (it's synchronous wrapper around async tasks)
                # But background_ingest is not async, it's a def.
                background_ingest(file_path, file_name, a_id, doc_id)

        # PREPARE FOR BACKGROUND
        # Save incoming files to disk
        upload_folder = os.path.join(os.getcwd(), "temp_uploads")
        os.makedirs(upload_folder, exist_ok=True)
        
        files_payload = [] # (filename, path, doc_id)
        
        for file in valid_incoming_files:
            filename = secure_filename(file.filename)
            temp_path = os.path.join(upload_folder, f"{uuid.uuid4()}_{filename}")
            file.save(temp_path)
            
            
            
            existing_match = existing_map.get(filename)
            if existing_match:
                # Add to deletions list to ensure we clean up old version
                if existing_match not in files_to_delete:
                    files_to_delete.append(existing_match)
            
            # Now create NEW DB record for this incoming file (start fresh)
            # If we delete the old row (via files_to_delete processing), we just make a new one.
            new_doc = AgentDocument(
                agent_id=agent_id,
                filename=filename,
                cloudinary_url="processing...",
                cloudinary_public_id="processing...",
                description=description
            )
            db.add(new_doc)
            db.flush()
            files_payload.append((filename, temp_path, new_doc.id))

        db.commit()
        
        # Start Master Thread
        # Use simple object dicts for deletions to avoid session issues in thread
        deletions_data = []
        for d in files_to_delete:
            deletions_data.append(type('obj', (object,), {
                'id': d.id, 
                'cloudinary_public_id': d.cloudinary_public_id,
                'cloudinary_url': d.cloudinary_url,
                'filename': d.filename
            }))
            
        thread = threading.Thread(
            target=background_sync,
            args=(agent_id, deletions_data, files_payload, upload_folder, description)
        )
        thread.start()

        return jsonify({
            "status": "success",
            "message": "Sync started: Deleting missing/old files, Uploading new versions.",
            "data": sync_results
        }), 200

    except Exception as e:
        db.rollback()
        print(f"Error in update: {e}")
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()



# ============================================================================
# ZOHO CRM INTEGRATION
# ============================================================================

@app.route("/api/integrations/zoho/configure", methods=["POST"])
@token_required
def configure_zoho_crm():
    """
    Step 1: Save Credentials & Generate OAuth URL (User Level)
    Payload: { "user_id", "client_id", "client_secret", "data_center_url" (optional) }
    """
    db = get_db_session()
    try:
        data = request.json
        user_id = data.get("user_id")
        
        if not user_id:
             return jsonify({"error": "Missing user_id"}), 400
             
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        client_id = Config.ZOHO_CLIENT_ID
        client_secret = Config.ZOHO_CLIENT_SECRET
        data_center_url = Config.ZOHO_DATA_CENTER_URL
        
        # if not client_id or not client_secret:
        #     return jsonify({"error": "Missing client_id or client_secret"}), 400

        # Save to User Config (Global)
        user_config = user.config or {}
        user_config["zoho_crm"] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "data_center_url": data_center_url,
            "status": "pending_auth"
        }
        user.config = user_config
        flag_modified(user, "config")
        
        db.commit()
        
        # Construct Auth URL
        redirect_uri = f"{Config.BASE_URL}/api/integrations/zoho/callback"
        
        # State: Pass user_id to callback so we know who matches
        state = user_id 
        
        auth_url = (
            f"{data_center_url}/oauth/v2/auth?"
            f"scope=ZohoCRM.modules.ALL,ZohoCRM.settings.fields.READ,ZohoCRM.org.READ&"
            f"client_id={client_id}&"
            f"response_type=code&"
            f"access_type=offline&" # Critical for Refresh Token
            f"redirect_uri={redirect_uri}&"
            f"state={state}"
        )
        
        return jsonify({
            "status": "pending",
            "auth_url": auth_url,
            "redirect_uri": redirect_uri 
        })

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/integrations/zoho/callback", methods=["GET"])
def zoho_callback():
    """
    Step 2: Handle Redirect, Exchange Code, Save Token
    """
    code = request.args.get("code")
    state = request.args.get("state") 
    error = request.args.get("error")
    
    if error:
        return jsonify({"error": f"Zoho Authorization Failed: {error}"}), 400
        
    if not code or not state:
        return jsonify({"error": "Invalid callback parameters"}), 400

    user_id = state
    db = get_db_session()
    
    try:
        # Refactoring to User-Level Storage
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found for state"}), 404
            
        user_config = user.config or {}
        zoho_conf = user_config.get("zoho_crm", {})
        
        # Also need to get Pending credentials from user config
        client_id = zoho_conf.get("client_id")
        client_secret = zoho_conf.get("client_secret")
        data_center_url = zoho_conf.get("data_center_url", "https://accounts.zoho.com")
        
        if not client_id or not client_secret:
            return jsonify({"error": "No pending global configuration found"}), 400
            
        # Exchange Code
        # IMPORTANT: redirect_uri must match exactly what was sent in Step 1
        redirect_uri = f"{Config.BASE_URL}/api/integrations/zoho/callback"
        
        tokens = ZohoPlugin.exchange_code_for_token(
            client_id, client_secret, code, redirect_uri, data_center_url
        )
        
        # Update User Global Config
        zoho_conf.update({
            "status": "connected",
            "connected_at": datetime.utcnow().isoformat(),
            "access_token": tokens["access_token"],
            "refresh_token": tokens.get("refresh_token") or zoho_conf.get("refresh_token"),
            "token_expiry": tokens["expiry_time"],
            "api_domain": tokens.get("api_domain")
        })
        
        user_config["zoho_crm"] = zoho_conf
        user.config = user_config
        flag_modified(user, "config")
        
        db.commit()
        
        # Return a simple HTML success page (or redirect to frontend)
        return """
        <html>
            <body style="font-family: sans-serif; text-align: center; padding-top: 50px;">
                <h1 style="color: green;">Zoho CRM Connected Successfully! ✅</h1>
                <p>You can close this window and return to the dashboard.</p>
                <script>window.opener.postMessage("zoho_connected", "*"); window.close();</script>
            </body>
        </html>
        """

    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()


@app.route("/api/integrations/zoho/configure", methods=["DELETE"])
@token_required
def delete_zoho_integration():
    """
    Delete Zoho CRM integration for a user.
    Removes credentials from User.config and disables all agents.
    Payload: { "user_id": "..." }
    """
    db = get_db_session()
    try:
        data = request.json
        user_id = data.get("user_id")
        
        if not user_id:
            return jsonify({"error": "Missing user_id"}), 400
            
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        # 1. Remove Zoho credentials from User.config
        user_config = user.config or {}
        if "zoho_crm" in user_config:
            del user_config["zoho_crm"]
            user.config = user_config
            flag_modified(user, "config")
        
        # 2. Disable Zoho for all user's agents
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        disabled_count = 0
        
        for agent in agents:
            agent_conf = agent.plugin_config or {}
            if "zoho_crm" in agent_conf:
                # Remove entire zoho_crm config (including enabled flag and fields)
                del agent_conf["zoho_crm"]
                agent.plugin_config = agent_conf
                flag_modified(agent, "plugin_config")
                disabled_count += 1
        
        db.commit()
        
        return jsonify({
            "message": "Zoho integration deleted successfully",
            "disabled_agents": disabled_count
        }), 200
        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()





@app.route("/api/integrations/zoho/fields/<user_id>", methods=["POST"])
@token_required
def configure_zoho_fields(user_id):
    """
    GET: Retrieve current field configuration for this agent.
    POST: Configure which fields to record in Zoho leads for this agent.
    Default fields (Name, Phone, Email, Company, Age, City) are always included.
    POST Payload: { "fields": ["summary", "action_items", "red_flags", "abuses", "transcript"] }
    """
    db = get_db_session()
    try:
        data = request.json
        agent_id = data.get("agent_id")
        
        if not agent_id:
            return jsonify({"error": "Missing agent_id"}), 400
        
        # Verify user exists
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
        
        # Get agent and verify it belongs to user
        agent = db.query(Agent).filter(Agent.id == agent_id, Agent.user_id == user_id).first()
        if not agent:
            return jsonify({"error": "Agent not found or does not belong to user"}), 404
        
        # Check if user has Zoho connected (CRITICAL: Must be connected before enabling agent)
        user_config = user.config or {}
        zoho_global = user_config.get("zoho_crm", {})
        is_user_connected = bool(zoho_global.get("client_id")) and zoho_global.get("status") == "connected"
        
        if not is_user_connected:
            return jsonify({
                "error": "Zoho CRM not connected for this user. Please connect your Zoho account first.",
                "has_credentials": False
            }), 400
        
        # Get optional fields from request
        optional_fields = data.get("fields", [])
        
        # Validate optional fields
        allowed_optional_fields = ["summary", "action_items", "red_flags", "abuses", "transcript"]
        invalid_fields = [f for f in optional_fields if f not in allowed_optional_fields]
        
        if invalid_fields:
            return jsonify({"error": f"Invalid fields: {', '.join(invalid_fields)}"}), 400
        
        # 1. DISABLE all other agents for this user (only one agent can be enabled at a time)
        all_user_agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        disabled_count = 0
        
        for other_agent in all_user_agents:
            other_conf = other_agent.plugin_config or {}
            if "zoho_crm" in other_conf:
                other_conf["zoho_crm"]["enabled"] = False
                other_conf["zoho_crm"]["optional_fields"] = []
                other_agent.plugin_config = other_conf
                flag_modified(other_agent, "plugin_config")
                disabled_count += 1
        
        # 2. ENABLE selected agent with field configuration
        plugin_config = agent.plugin_config or {}
        if "zoho_crm" not in plugin_config:
            plugin_config["zoho_crm"] = {}
            
        plugin_config["zoho_crm"]["enabled"] = True
        plugin_config["zoho_crm"]["optional_fields"] = optional_fields
        agent.plugin_config = plugin_config
        flag_modified(agent, "plugin_config")
        
        db.commit()
        
        return jsonify({
            "message": "Zoho field configuration updated successfully",
            "fields": optional_fields,
            "agent_id": agent.id,
            "agent_name": agent.name
        })

        
    except Exception as e:
        db.rollback()
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()



@app.route("/api/agents/<agent_id>/integrations/zoho/leads", methods=["POST"])
@token_required
def create_zoho_lead_api(agent_id):
    """
    Create a Lead in Zoho CRM for the specified agent.
    """
    db = get_db_session()
    try:
        agent = db.query(Agent).filter_by(id=agent_id).first()
        print("AGENT", agent)
        if not agent:
            return jsonify({"error": "Agent not found"}), 404
            
        config = agent.plugin_config or {}
        user = agent.user
        
        # Check enabled status from AGENT config
        if not config.get("zoho_crm", {}).get("enabled"):
             return jsonify({"error": "Zoho CRM disabled for this agent"}), 400
             
        # Check credentials from USER config
        if not user or not user.config or not user.config.get("zoho_crm", {}).get("client_id"):
             return jsonify({"error": "Zoho CRM not connected for this user"}), 400
             
        zoho_conf = user.config["zoho_crm"]
        lead_data = request.json
        if not lead_data:
            return jsonify({"error": "Missing lead data"}), 400
            
        # Inject Agent Info for tracking
        lead_data["agent_id"] = agent.id
        lead_data["agent_name"] = agent.name
            
        # Call Plugin
        try:
            result = ZohoPlugin.create_lead(zoho_conf, lead_data)
            
            # Check if token was refreshed and update USER DB
            if result.get("updated_config"):
                user_config = user.config
                user_config["zoho_crm"] = result["updated_config"]
                user.config = user_config
                flag_modified(user, "config")
                db.commit()
                
            return jsonify(result), 201
            
        except Exception as e:
            return jsonify({"error": str(e)}), 500
            
    finally:
        db.close()

@app.route("/api/integrations/zoho/leads/<user_id>", methods=["GET"])
#@token_required
def get_user_zoho_leads(user_id):
    """
    Fetch all leads for a user from Zoho, grouped by Agent.
    Parses 'Agent Id' from description to group them.
    """
    db = get_db_session()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
            return jsonify({"error": "User not found"}), 404
            
        user_config = user.config or {}
        zoho_conf = user_config.get("zoho_crm")
        
        # Check credentials
        if not zoho_conf or not zoho_conf.get("client_id") or zoho_conf.get("status") != "connected":
             return jsonify({"error": "Zoho CRM not connected for this user"}), 400
             
        limit = request.args.get("limit", 100, type=int)
        
        try:
            result = ZohoPlugin.get_leads(zoho_conf, limit=limit)
            
             # Check if token was refreshed and update USER DB
            if result.get("updated_config"):
                user_config = user.config
                user_config["zoho_crm"] = result["updated_config"]
                user.config = user_config
                flag_modified(user, "config")
                db.commit()
            
            leads = result.get("leads", [])
            org_id = result.get("org_id")
            
            # Group by Agent
            # Structure: [ {agent_id: [leads...]}, {agent_id: [leads...]} ]
            
            # Helper to parse description
            def get_agent_from_desc(desc):
                if not desc: return None, None
                a_id = None
                a_name = None
                for line in desc.split('\n'):
                    if "Agent Id:" in line:
                        a_id = line.split("Agent Id:")[1].strip()
                    if "Agent Name:" in line:
                        a_name = line.split("Agent Name:")[1].strip()
                return a_id, a_name

            grouped_leads = {} # Map agent_id -> list of leads
            unknown_leads = []
            
            for lead in leads:
                desc = lead.get("Description")
                a_id, a_name = get_agent_from_desc(desc)
                
                lead_obj = {
                    "lead_id": lead.get("id"),
                    "Agent": a_name or "Unknown",
                    "datetime": lead.get("Created_Time"),
                    "zoho_link": lead.get("zoho_url")
                }
                
                if a_id:
                    if a_id not in grouped_leads:
                        grouped_leads[a_id] = []
                    grouped_leads[a_id].append(lead_obj)
                else:
                    # Try to match by Agent Name if ID missing? 
                    # For now put in 'Unknown' or maybe ignore?
                    # User asked for "all leads generated by each agent".
                    # If we can't identify agent, maybe put in 'manual_or_other'
                    pass
            
            # Format Response
            response_data = []
            for a_id, lead_list in grouped_leads.items():
                response_data.append({a_id: lead_list})
                
            return jsonify({"data": response_data}), 200

        except Exception as e:
            return jsonify({"error": str(e)}), 500
            
    finally:
        db.close()





@app.route("/api/plugins/zoho/configuration", methods=["GET"])
@token_required
def get_configration_zoho_plugin():
    """
    Get Zoho Plugin Configuration using user_id (Global + Agent Status).
    Mimics Google Plugin structure.
    """
    user_id = request.args.get('user_id')
    
    if not user_id:
         return jsonify({"error": "Missing query parameter. Provide 'user_id'"}), 400
         
    db = get_db_session()
    try:
        user = db.query(User).filter(User.id == user_id).first()
        if not user:
             return jsonify({"error": "User not found"}), 404
             
        # 1. Get Global Config (For Zoho this is empty currently, but prepared)
        user_config = user.config or {}
        zoho_global_conf = user_config.get("zoho_crm", {})
        
        # 2. Get Agent Statuses
        agents = db.query(Agent).filter(Agent.user_id == user_id).all()
        
        enabled_agent = None
        
        for agent in agents:
            agent_conf = agent.plugin_config or {}
            zoho_conf = agent_conf.get("zoho_crm", {})
            
            # Check if enabled (Now only depends on enabled flag, credentials are global)
            is_enabled = zoho_conf.get("enabled", False)
            
            # Only include agents that have Zoho enabled
            if not is_enabled:
                continue
            
            # Get field configuration (optional fields only)
            optional_fields = zoho_conf.get("optional_fields", [])
            
            enabled_agent = {
                "agent_id": agent.id,
                "agent_name": agent.name,
                "has_credentials": is_enabled,
                "fields": optional_fields
            }
            break  # Only return first enabled agent
            
        # Return single object or empty object if no enabled agent
        if not enabled_agent and zoho_global_conf:
            enabled_agent = {
                "agent_id": None,
                "agent_name": None,
                "has_credentials": True,
                "fields": None
            }
        return jsonify(enabled_agent if enabled_agent else {})

    except Exception as e:
        return jsonify({"error": str(e)}), 500
    finally:
        db.close()




def extract_base_url(api_domain):
    """Helper to guess accounts URL from API domain if needed, simplistic."""
    # E.g. www.zohoapis.com -> accounts.zoho.com
    # E.g. www.zohoapis.eu -> accounts.zoho.eu
    if not api_domain: return None
    if ".eu" in api_domain: return "https://accounts.zoho.eu"
    if ".in" in api_domain: return "https://accounts.zoho.in"
    if ".com.cn" in api_domain: return "https://accounts.zoho.com.cn"
    if ".com.au" in api_domain: return "https://accounts.zoho.com.au"
    return "https://accounts.zoho.com"


@app.route("/api/users/call_recording", methods=["POST", "PUT"])
@token_required
def update_call_recording():

    db = get_db_session()
    
    data = request.json
    user_id = data.get("user_id")
    call_recording_value = data.get("call_recording")

    if user_id is None and call_recording_value is None:
        return jsonify({"message": "user_id and call_recording are required"}), 400

    # Fetch user
    user = db.query(User).filter_by(id=user_id).first()
    if not user:
        return jsonify({"message": "User not found"}), 404

    # If call_recording is False, check agents for additional fields
    if not call_recording_value:
        agents = db.query(Agent).filter_by(user_id=user_id).all()
        removed_any = False  # flag to check if we removed anything

        for agent in agents:
            plugin_config = agent.plugin_config or {}
            zoho = plugin_config.get("zoho_crm")
            if zoho:
                optional_fields = zoho.get("optional_fields", [])                
                # Only remove if optional_fields has any value
                if optional_fields and any(optional_fields):  
                    removed_any = True
                    print(f"Agent {agent.name} optional_fields Found!")
                    break 

        # Return appropriate response
        if removed_any:
            return jsonify({"message": f"removed optional_fields from agents", "agent_name":f"{agent.name}"}), 200
        else:
            user.call_recording = False
            db.commit()
            return jsonify({"message": "success"}), 200

    # If call_recording is True, just update
    user.call_recording = True
    db.commit()
    return jsonify({"message": "success"}), 200


CALL_COST_TEST = float(os.getenv("CALL_COST_TEST", 0.05))
CALL_COST_WEB = float(os.getenv("CALL_COST_WEB", 0.05))
CALL_COST_INBOUND = float(os.getenv("CALL_COST_INBOUND", 0.05))
CALL_COST_OUTBOUND = float(os.getenv("CALL_COST_OUTBOUND", 0.05))


@app.route("/api/billing/summary", methods=["POST"])
@token_required
def billing_summary():
    db = get_db_session()
    data = request.json

    user_id = data.get("user_id")
    if not user_id:
        return jsonify({"error": "user_id is required"}), 400

    # ✅ Resolve user via Agent OR Campaign
    base_query = (
        db.query(CallLog)
        .outerjoin(Agent, CallLog.agent_id == Agent.id)
        .outerjoin(Campaign, CallLog.campaign_id == Campaign.id)
        .filter(
            or_(
                Agent.user_id == user_id,
                Campaign.user_id == user_id
            )
        )
    )

    # Aggregate function with cost recalculation per minute
    def aggregate(query, call_type_cost=None):
        total_seconds = query.with_entities(
            func.coalesce(func.sum(CallLog.duration_seconds), 0)
        ).scalar()

        total_minutes = round(total_seconds / 60, 2)

        # If call_type_cost is provided, recalc cost per minute
        total_cost = 0.0
        if call_type_cost:
            # duration in minutes
            minutes = total_seconds / 60
            total_cost = round(minutes * call_type_cost, 6)

        return {
            "time": total_minutes,
            "cost": float(total_cost)
        }

    # Categories
    inbound = aggregate(
        base_query.filter(CallLog.direction == CallDirection.INBOUND),
        call_type_cost=CALL_COST_INBOUND
    )

    outbound = aggregate(
        base_query.filter(CallLog.direction == CallDirection.OUTBOUND),
        call_type_cost=CALL_COST_OUTBOUND
    )

    web_call = aggregate(
        base_query.filter(
            CallLog.direction == CallDirection.WEBCALL
        ),
        call_type_cost=CALL_COST_WEB
    )

    test_call = aggregate(
        base_query.filter(
            CallLog.direction == CallDirection.TESTCALL
        ),
        call_type_cost=CALL_COST_TEST
    )

    return jsonify({
        "inbound": inbound,
        "outbound": outbound,
        "web_call": web_call,
        "test_call": test_call
    }), 200


# -------------------------------------------------------------------------
# GOOGLE CALENDAR BACKEND API (For Agent)
# -------------------------------------------------------------------------

def get_calendar_service_for_agent(agent_id: str):
    """
    Helper to resolve credentials for an Agent (Inheritance Logic).
    Returns (GoogleCalendarService, None) or (None, ErrorMessage).
    """
    db = get_db_session()
    try:
        agent = db.query(Agent).filter_by(id=agent_id).first()
        if not agent:
            return None, "Agent not found"
        
        user = db.query(User).filter_by(id=agent.user_id).first()
        if not user:
            return None, "User not found"

        # Load Configs
        plugin_config = agent.plugin_config or {}
        agent_google = plugin_config.get("google", {})
        
        # ---------------------------------------------------------
        # 1. Credentials Resolution
        # ---------------------------------------------------------
        is_agent_google_enabled = agent_google.get("enabled", False)
        credentials = agent_google.get("credentials")
        has_valid_agent_creds = credentials and credentials.get("refresh_token")
        
        # Fallback to User if Agent doesn't have valid creds (but is enabled)
        if is_agent_google_enabled and not has_valid_agent_creds:
            if user.config and "google" in user.config:
                user_google = user.config["google"]
                if user_google.get("credentials"):
                    credentials = user_google["credentials"]
                    # print(f"DEBUG: Inherited Google Credentials from User for Agent {agent.name}")
        
        if not credentials:
             return None, "No Google Credentials found for Agent or User."

        # ---------------------------------------------------------
        # 2. Working Hours Resolution (Independent of Credentials)
        # ---------------------------------------------------------
        working_hours = agent_google.get("working_hours")
        
        if not working_hours:
            # Fallback to User Working Hours
            if user.config:
                if "availability" in user.config: # Top level availability
                     working_hours = user.config["availability"]
                elif "google" in user.config:
                    # Check both 'working_hours' and 'availability' inside google config
                    if "working_hours" in user.config["google"]:
                        working_hours = user.config["google"]["working_hours"]
                    elif "availability" in user.config["google"]:
                        working_hours = user.config["google"]["availability"]
        
        # 3. Timezone Injection (if missing in WH)
        if working_hours and "timezone" not in working_hours:
             # Try User Config Timezone
             tz = None
             if user.config:
                 tz = user.config.get("timezone")
                 if not tz and "google" in user.config:
                     tz = user.config["google"].get("timezone")
             
             if tz:
                 # Avoid mutating DB object reference if possible, copy
                 working_hours = working_hours.copy() if isinstance(working_hours, dict) else working_hours
                 if isinstance(working_hours, dict):
                     working_hours["timezone"] = tz

        # Timezone for Service
        service_timezone = "UTC"
        if working_hours and isinstance(working_hours, dict):
            service_timezone = working_hours.get("timezone", "UTC")
            
        # FIX: Hardcode PKT if still UTC (User Requirement)
        if service_timezone == "UTC":
            print(f"DEBUG: Defaulting Timezone to Asia/Karachi (Was UTC)")
            service_timezone = "Asia/Karachi"
            if isinstance(working_hours, dict):
                working_hours["timezone"] = service_timezone
        
        calendar_service = GoogleCalendarService(credentials, working_hours, service_timezone)
        return calendar_service, None
    finally:
        db.close()


@app.route('/api/lk-agent/calendar/check', methods=['POST'])
def check_calendar_availability():
    """
    Backend API for Agent to check availability without direct Google Access.
    Payload: { "agent_id": "...", "start_time": "...", "end_time": "..." }
    """
    print(f"DEBUG: [Backend] Calendar Check Endpoint Hit")
    passkey = request.headers.get('x-agent-passkey')
    if passkey != os.getenv('AGENT_PASSKEY'):
        print(f"DEBUG: [Backend] Unauthorized: {passkey}")
        return jsonify({"details": "Unauthorized"}), 401

    data = request.json
    print(f"DEBUG: [Backend] Received Check Payload: {data}")
    agent_id = data.get("agent_id")
    start = data.get("start_time")
    
    # Bugfix: If 'end_time' is missing, default or handle it
    end = data.get("end_time")
    
    if not agent_id or not start or not end:
        print("DEBUG: [Backend] Missing arguments")
        return jsonify({"available": False, "message": "Missing arguments"}), 400

    service, error = get_calendar_service_for_agent(agent_id)
    if error:
        print(f"DEBUG: [Backend] Service Error: {error}")
        return jsonify({"available": False, "message": error}), 200 # Return 200 so agent can read msg

    print(f"DEBUG: [Backend] Calling Service check_availability({start}, {end})")
    result_json = service.check_availability(start, end)
    print(f"DEBUG: [Backend] Result: {result_json}")
    return Response(result_json, mimetype='application/json')


@app.route('/api/lk-agent/calendar/book', methods=['POST'])
def book_calendar_event():
    """
    Backend API for Agent to Book Event.
    Payload: { "agent_id": "...", "summary": "...", "start_time": "...", "end_time": "...", "email": "..." }
    """
    print(f"DEBUG: [Backend] Calendar Book Endpoint Hit")
    passkey = request.headers.get('x-agent-passkey')
    if passkey != os.getenv('AGENT_PASSKEY'):
        return jsonify({"details": "Unauthorized"}), 401

    data = request.json
    print(f"DEBUG: [Backend] Received Book Payload: {data}")
    agent_id = data.get("agent_id")
    summary = data.get("summary")
    start = data.get("start_time")
    end = data.get("end_time")
    email = data.get("email")

    if not agent_id or not summary or not start or not end:
        return jsonify({"error": "Missing arguments"}), 400

    service, error = get_calendar_service_for_agent(agent_id)
    if error:
        print(f"DEBUG: [Backend] Service Error: {error}")
        return jsonify({"error": error}), 200

    # 1. Execute Booking (Google API)
    result_json = service.create_event(summary, start, end, email)
    print(f"DEBUG: [Backend] Booking Result: {result_json}")
    
    # 2. Atomic Database Save (Professional Architecture)
    try:
        res_data = json.loads(result_json)
        if "status" in res_data and res_data["status"] == "success":
             print(f"DEBUG: [Backend] Saving Event to Database...")
             db = get_db_session()
             try:
                 # Parse ISO Dates
                 start_dt = datetime.fromisoformat(start)
                 end_dt = datetime.fromisoformat(end) if end else None
                 
                 meet_link = res_data.get("meet_link") or res_data.get("link")
                 
                 new_event = ScheduledEvent(
                    agent_id=agent_id,
                    event_name=summary,
                    start_time=start_dt,
                    end_time=end_dt,
                    attendees=[email] if email else [],
                    google_event_link=meet_link
                 )
                 db.add(new_event)
                 db.commit()
                 print(f"✅ [Backend] Event Saved to DB: ID {new_event.id}")
             except Exception as db_err:
                 db.rollback()
                 print(f"⚠️ [Backend] DB Save Failed: {db_err}")
             finally:
                 db.close()
    except Exception as parse_err:
        print(f"⚠️ [Backend] Failed to parse result for DB save: {parse_err}")

    return Response(result_json, mimetype='application/json')

@app.route('/api/admin/logs', methods=['POST'])
@admin_token_required
def api_get_logs():
    # Get all parameters from the JSON body
    data = request.get_json(silent=True) or {}
    
    page = int(data.get('page', 1))
    method = data.get('method', '')
    endpoint = data.get('endpoint', '')
    status = data.get('status', '')
    errors = data.get('errors', False) # Boolean from JSON
    email = data.get('email', '') # New parameter
    per_page = int(data.get('per_page', 10))
    time = data.get('time', 'all')

    # Single call to the audit class including the new email parameter
    result = audit_logger.get_logs(page, per_page, method, endpoint, status, errors, time)
    return jsonify(result)

if __name__ == "__main__":
    app.run(debug=Config.DEBUG, host="0.0.0.0", port=5001)