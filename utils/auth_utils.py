from functools import wraps
from datetime import datetime
import os
import asyncio
from flask import request, jsonify

# Local imports
from database import get_db_session
from models import User

def token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None

        # Get token from header
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            token = auth_header.split(" ")[1] if " " in auth_header else auth_header

        if not token:
            return jsonify({"error": "Unauthorized Access"}), 401

        db = get_db_session()
        try:
            user = db.query(User).filter_by(reset_token=token).first()
            
            # If token does not match
            if not user:
                return jsonify({"error": "Unauthorized Access"}), 401

            # If token expired
            if user.reset_token_expiry < datetime.utcnow():
                return jsonify({"error": "Token expired"}), 401
                
        finally:
            db.close()
        
        # Check if the decorated function is async
        if asyncio.iscoroutinefunction(f):
            return asyncio.run(f(*args, **kwargs))
        
        return f(*args, **kwargs)

    return decorated

def admin_token_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None

        # 1. Access the JSON payload
        data = request.get_json(silent=True) or {}
        email_in_payload = data.get('email')

        # 2. Validate against configured admin email (Must be set in ENV)
        required_email = os.getenv("ADMIN_EMAIL")
        
        # If ADMIN_EMAIL is not set, block access as a security measure
        if not required_email or email_in_payload != required_email:
            return jsonify({"error": "Unauthorized Access"}), 401

        # Get token from header
        if 'Authorization' in request.headers:
            auth_header = request.headers['Authorization']
            token = auth_header.split(" ")[1] if " " in auth_header else auth_header

        if not token:
            return jsonify({"error": "Unauthorized Access"}), 401

        db = get_db_session()
        try:
            user = db.query(User).filter_by(reset_token=token).first()
            
            # If token does not match
            if not user:
                return jsonify({"error": "Unauthorized Access"}), 401

            # If token expired
            if user.reset_token_expiry < datetime.utcnow():
                return jsonify({"error": "Token expired"}), 401
                
        finally:
            db.close()
            
        # Check if the decorated function is async
        if asyncio.iscoroutinefunction(f):
            return asyncio.run(f(*args, **kwargs))
        
        return f(*args, **kwargs)

    return decorated