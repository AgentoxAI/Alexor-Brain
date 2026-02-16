<div align="center">
    <img src="static/images/alexor_logo_bg.png" alt="Alexor Logo" width="400"/>
    <br/>
    <b>AI Voice Agent Platform - Backend Quick Start</b>
</div>

# 🚀 Quick Start Guide

This guide will help you set up the Agentox Alexor backend server locally for development.

## Prerequisites

- **Python 3.11+**
- **PostgreSQL Database** (Local or Cloud like Neon/Supabase)
- **LiveKit Server** (Cloud or Local)
- **OpenAI API Key**
- **Twilio Account** (Optional, for SIP Trunks)

## Local Development Setup

### 1. Clone the Repository
```bash
git clone <repository-url>
cd Agentox-Alexor-backend
```

### 2. Create Virtual Environment
```bash
# Create venv
python3 -m venv venv

# Activate venv
# On macOS/Linux:
source venv/bin/activate
# On Windows:
# venv\Scripts\activate
```

### 3. Install Dependencies
```bash
pip install -r requirements.txt
```
> **Note:** on macOS, if you encounter `PyMuPDF` or `fitz` issues, ensure you have the correct system libraries or reinstall `pymupdf` specifically.

### 4. Environment Configuration
Copy the example environment file and update it with your credentials.
```bash
cp .env.local.example .env.local
```
**Critical Variables to Set in `.env.local`:**
- `DATABASE_URL`: Your PostgreSQL connection string.
- `OPENAI_API_KEY`: [Get Key Here](https://platform.openai.com/api-keys).
- `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`: [Create Project Here](https://cloud.livekit.io/).
- `AGENT_PASSKEY`: Secure key for agent-backend communication.
- **`BACKEND_BASE_URL`**: Your public backend URL (e.g. `https://api.yourdomain.com` or `https://xxxx.ngrok-free.app`). Critical for Agent callbacks.

### 5. Initialize Database
Run the following Python one-liner to create the necessary tables:
```bash
python3 -c "from database import init_db; init_db()"
```
*You should see "Database initialized successfully!"*

### 6. Voice Agent Configuration (Critical)
The Voice Agent runs as a separate process and needs its own configuration.
```bash
cp voice_agent_deployment/.env.local.example voice_agent_deployment/.env.local
```
Update `voice_agent_deployment/.env.local` with your **OpenAI API Key**, **LiveKit URL/Secret**, and **Backend URL**.

---

## 🏃‍♂️ Running the Application

The backend consists of two main components: the API Server and the Campaign Worker.

### 1. Start the API Server (Terminal 1)
```bash
python3 app.py
```
*Server will start at `http://localhost:5001`*

### 2. Start the Campaign Worker (Terminal 2)
This worker handles background campaign processing and dialing logic.
```bash
python3 campaign_worker.py
```

---

## Next Steps

- **[Detailed Backend Documentation](./BACKEND_DOCUMENTATION.md)**: Read about Architecture, LiveKit Trunking, and Billing.

---

**Made with ❤️ by the Alexor Team**

**Last Updated**: February 13, 2026 | **Version**: 1.0.0
