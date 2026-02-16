# Backend Documentation - Agentox Alexor

<div align="center">
    <img src="static/images/alexor_logo_bg.png" alt="Alexor Logo" width="400"/>
    <br/>
    <b>AI Voice Agent Platform - Backend Core</b>
</div>

This document provides a comprehensive overview of the Agentox Alexor backend architecture, features, and setup. A fully open-source Voice AI platform.

## 1. Code Structure

The project follows a modular Flask application structure with a focus on service-based architecture.

| File/Directory | Description |
|---|---|
| **`app.py`** | **The Core.** The main entry point for the Flask API. Handles HTTP requests, authentication, DB initialization call logging, webhook processing, and LiveKit agent dispatching. |
| **`campaign_worker.py`** | **The Orchestrator.** A separate background process that continuously polls for active campaigns, manages call concurrency, and initiates outbound calls via LiveKit. |
| **`services/call_service.py`** | **Call Logic Hub.** Centralized logic for initiating calls. Handles DB logging, Metadata construction (Prompts, RAG), and async dispatching to LiveKit. |
| **`services/trunk_service.py`** | **Automation Engine.** Handles zero-touch SIP Trunk provisioning. Automatically finds/creates trunks, configures termination/origination, and manages credentials. |
| **`models.py`** | **The Schema.** Contains all SQLAlchemy database models definition (User, Agent, Campaign, CallLog, etc.). |
| **`config.py`** | **Configuration.** Centralized configuration management using environment variables. |
| **`voice_agent_deployment/agent.py`** | **The Voice Brain.** The actual LiveKit Agent code. This defines how the AI speaks, listens, and uses tools (Calendar, RAG). |
| **`voice_agent_deployment/calendar_tool.py`** | **Calendar Logic.** Encapsulates Google Calendar API calls (`create_event`, `check_availability`) used by the agent. |
| **`utils/upload_and_ingest.py`** | **RAG Pipeline.** Handles file uploads to Cloudinary and ingestion into Qdrant vector database. |
| **`utils/rag_engine.py`** | **RAG Search.** Performs semantic search queries against Qdrant to retrieve relevant document chunks for the agent. |
| **`utils/auth_utils.py`** | **Security.** Helper functions for JWT token generation, password hashing (bcrypt), and authentication decorators. |
| **`plugins/`** | **Integrations.** Modules for external services like Zoho CRM and Google Calendar. |
| **`sql_scripts/commands.sql`** | **Real-Time Triggers.** Sets up PostgreSQL `LISTEN/NOTIFY` triggers to alert the worker immediately when a campaign is started or stopped. |

### 1.1. Required Credentials & Platforms

Before running the backend, ensure you have accounts and API keys from the following platforms:

- **OpenAI API Key**: [Get Key Here](https://platform.openai.com/api-keys) (Required for LLM & TTS).
- **LiveKit Cloud**: [Create Project Here](https://cloud.livekit.io/) (Required for Voice Infrastructure).
- **Twilio Console**: [Get Account SID Here](https://console.twilio.com/) (Optional, for Phone Numbers/SIP).
- **Cloudinary**: [Dashboard Here](https://cloudinary.com/console) (Required for Document Storage).
- **Qdrant Cloud**: [Dashboard Here](https://cloud.qdrant.io/) (Required for Vector DB).
- **Google Cloud Console**: [Credentials Page](https://console.cloud.google.com/apis/credentials) (Optional, for Calendar Integration).
- **Zoho CRM Developer Console**: [API Console](https://api-console.zoho.com/) (Optional, for CRM Integration).

## 2. LiveKit Usage & SDKs

The backend leverages LiveKit for all real-time voice and video communication:
- **Transport**: WebRTC for browser calls, SIP for telephony.
- **Agent Framework**: Uses `livekit-agents` Python SDK to run AI agents that connect to rooms.
- **Server SDK**: Uses `livekit-server-sdk-python` for backend operations like creating tokens, dispatching agents, and managing SIP trunks.
- **SIP Trunking**: Connects with Twilio (or other SIP providers) to enable inbound/outbound phone calls.
- **Dispatch**: Uses `agent_dispatch` API to dynamically assign specific AI agents (with their prompts/voices) to specific rooms.

## 3. Database Usage (Deep Dive)

The system uses **Three Key Data Stores**:

1.  **Primary Database (PostgreSQL)**
    -   **Purpose:** Stores specific business logic data.
    -   **Connection:** `DATABASE_URL`.
    -   **Tables:** `users`, `agents`, `campaigns`, `call_logs`, `contacts`, `twilio_configs`.
    -   **Notifier:** Uses PostgreSQL's `LISTEN/NOTIFY` feature (via `commands.sql`) to push real-time updates to the `campaign_worker`.

2.  **Vector Database (Qdrant)**
    -   **Purpose:** AI Knowledge Base (RAG).
    -   **Data:** Stores semantic embeddings of uploaded PDF/Text documents.
    -   **Logic:** When an agent queries knowledge, it searches here for "nearest neighbor" text chunks.

3.  **File Storage (Cloudinary)**
    -   **Purpose:** Secure cloud storage for raw documents (PDFs, Images).
    -   **Workflow:** Files are uploaded to Cloudinary -> URL is generated & stored in `agent_documents` -> Text is extracted -> Embeddings are sent to Qdrant.
    -   **Reason:** Keeps the database light and ensures files are accessible globally.

## 4. LiveKit Setup & Trunking Automation

### What is a SIP Trunk?
A SIP Trunk is a virtual phone line that connects your Voice Agent to the Public Switched Telephone Network (PSTN - aka regular phones).

### Origination vs. Termination
1.  **Termination (Outbound)**: 
    -   **Function:** Your Agent -> LiveKit -> Twilio -> Real Phone.
    -   **How it works:** LiveKit sends a SIP invite to Twilio, which "terminates" the call to the destination number.
    -   **Credential:** LiveKit needs Twilio's SIP username/password to authorize the call.

2.  **Origination (Inbound)**:
    -   **Function:** Real Phone -> Twilio -> LiveKit -> Agent.
    -   **How it works:** When someone calls your Twilio number, Twilio looks at its "Voice URL" (Origination URI). We set this to your LiveKit SIP URI (e.g., `sip.livekit.cloud`).
    -   **Routing:** Twilio forwards the call to LiveKit. LiveKit checks the `to` number, matches it to an `inbound_trunk` ID, and dispatches the Agent.

### Starts Smart Automation (`trunk_service.py`)
The system handles all SIP configuration automatically using the **Twilio Python SDK**. No manual Twilio setup is required.
1.  **Smart Provisioning:** Detects if a trunk already exists for the phone number and reuses it.
2.  **Credential Management:** Automatically creates secure SIP credentials and associates them with the trunk.
3.  **URI Configuration:** Automatically sets the Termination Domain and Origination URI to point to LiveKit.
4.  **LiveKit Sync:** Uses the LiveKit SDK to create the corresponding Inbound and Outbound trunk definitions in your LiveKit project instantly.

## 5. Agent Creation & Features

Agents are created via the `/api/agents` endpoint.
- **System Prompt**: Defines the agent's personality and instructions.
- **Voice ID**: Selects the TTS voice (e.g., OpenAI Alloy, Deepgram Aura).
- **RAG Tool**: Can be enabled to allow the agent to search uploaded documents using `query_knowledge_base`.
- **Integrations**: Agents can be equipped with Tools (Calendar, CRM) via the `plugins` module.

## 6. Integrations & Tools

The platform includes robust integrations with major external services:

### 📅 Google Calendar
- **OAuth2 Authentication**: Securely connects to user accounts.
- **Smart Booking**: Checks `free/busy` status before booking.
- **Working Hours**: Enforces defined working hours (e.g., Mon-Fri 9-5) in the Agent's timezone.
- **Auto-Meet**: Automatically adding Google Meet links to events.
- **Timezone Awareness**: Handles timezone conversions automatically during calls.

### 💼 Zoho CRM
- **Lead Capture**: Automatically creates leads in Zoho CRM from voice calls.
- **Field Mapping**: Maps custom fields extracted during the conversation to CRM columns.
- **Deep Linking**: Generates direct URLs to the created CRM records.
- **Token Management**: Handles OAuth refresh tokens automatically to keep the connection alive.

## 7. Environment Variables (.env)

| Variable | Description |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string (postgresql://user:pass@host/db) |
| `OPENAI_API_KEY` | Key for LLM (GPT-4o/Mini) and STT/TTS |
| `LIVEKIT_URL` | WebSocket URL for LiveKit server |
| `LIVEKIT_API_KEY` | LiveKit API Key |
| `LIVEKIT_API_SECRET` | LiveKit API Secret |
| `CLOUDINARY_CLOUD_NAME` | Cloudinary Cloud Name for file storage |
| `CLOUDINARY_API_KEY` | Cloudinary API Key |
| `CLOUDINARY_API_SECRET` | Cloudinary API Secret |
| `QDRANT_URL` | URL for Qdrant Vector DB |
| `QDRANT_API_KEY` | API Key for Qdrant |
| `AGENT_PASSKEY` | Shared secret for securing Agent <-> Backend internal API calls |
| `BACKEND_BASE_URL` | The public URL of your backend (e.g. `https://api.yourdomain.com` or `https://xxxx.ngrok-free.app`). Used by the Agent to report call status. |
| `ZOHO_CLIENT_ID` | (Optional) Zoho CRM OAuth Client ID. |
| `ZOHO_CLIENT_SECRET` | (Optional) Zoho CRM OAuth Client Secret. |

### 8.1. High-Level System Architecture

```mermaid
graph TD
    %% Styling Definitions
    classDef client fill:#e1f5fe,stroke:#01579b,stroke-width:2px,color:#01579b;
    classDef core fill:#e8f5e9,stroke:#2e7d32,stroke-width:2px,color:#1b5e20;
    classDef ai fill:#f3e5f5,stroke:#7b1fa2,stroke-width:2px,color:#4a148c;
    classDef data fill:#fff3e0,stroke:#e65100,stroke-width:2px,color:#e65100;
    classDef ext fill:#eceff1,stroke:#455a64,stroke-width:2px,color:#37474f;

    subgraph Client_Layer ["📱 Client Layer"]
        USER["User Dashboard / React"]:::client
        WEBR["WebRTC Client"]:::client
    end

    subgraph Agentox_Cloud ["☁️ Agentox Backend Core"]
        APP["Flask API (app.py)"]:::core
        WORKER["Campaign Worker"]:::core
        AUTH["Auth Service"]:::core
        
        subgraph Data_Persistence ["💾 Data Layer"]
            DB[("PostgreSQL Primary")]:::data
            QDRAN[("Qdrant Vector DB")]:::data
            CLOUD[("Cloudinary Storage")]:::data
        end
    end

    subgraph Voice_Infrastructure ["🎙️ Voice Infrastructure"]
        LK["LiveKit Server"]:::ext
        TRUNK["Twilio SIP Trunk"]:::ext
        PSTN(("PSTN Network")):::ext
    end

    subgraph AI_Engine ["🧠 Agentox AI Engine"]
        AGENT["Voice Agent (agent.py)"]:::ai
        LLM["OpenAI GPT-4o"]:::ai
        PLUGINS["Plugins: Zoho/Calendar"]:::ai
    end

    %% Connections
    USER -->|REST API / HTTPS| APP
    WEBR -->|WebRTC Audio| LK
    
    APP -->|Read/Write| DB
    APP -->|Vector Search| QDRAN
    APP -->|File Upload| CLOUD
    
    WORKER -->|Polls| DB
    WORKER -->|SIP Dispatch| LK
    
    DB -.->|NOTIFY campaign_updates| WORKER

    LK <-->|SIP Signaling| TRUNK
    TRUNK <-->|Voice| PSTN

    AGENT <-->|WebSocket| LK
    AGENT -->|Context/Tools| APP
    AGENT -->|Inference| LLM
    AGENT -->|Integrations| PLUGINS
    AGENT -->|Retrieve Context| QDRAN
```

### 8.2. Outbound Campaign Sequence Diagram

This diagram illustrates the flow when a campaign triggers an outbound call.

```mermaid
sequenceDiagram
    participant C as Campaign Worker
    participant DB as PostgreSQL
    participant T as Twilio SIP
    participant L as LiveKit Server
    participant A as Agentox AI Agent
    participant U as User (Phone)

    Note over C, DB: 1. Detect Active Campaign (NOTIFY Trigger)
    C->>T: 2. Dial Phone Number via SIP
    T->>U: 3. Rings Phone
    U->>T: 4. Answers Call
    T->>L: 5. SIP Call Connected
    L->>L: 6. Triggers Dispatch Rule
    L->>A: 7. Spawns Agent Process
    A->>L: 8. Agent Joins Room
    A->>U: 9. "Hello, I am calling from Agentox..."
    loop Conversation
        U->>A: Speaks
        A->>U: Responds (GPT-4o)
    end
    U->>T: 10. Hangs Up
    T->>L: 11. Call Ended
    A->>DB: 12. Save Call Log & Audio
```

### 8.3. RAG Data Pipeline

This diagram shows how documents are processed for the AI Knowledge Base.

```mermaid
graph LR
    %% Data Flow
    DOC[PDF Document] -->|Upload| API[API Endpoint]
    API -->|Store Raw File| CLD[Cloudinary]
    API -->|Extract Text| TXT[Text Chunks]
    TXT -->|Generate Embeddings| OAI[OpenAI Ada-002]
    OAI -->|Upsert Vectors| QDR[Qdrant DB]
    
    subgraph Query_Time [🔍 Detection Time]
        UserQ[User Query] -->|Search| QDR
        QDR -->|Relevant Context| AGT[Agent Prompt]
        AGT -->|Response| LLM[GPT-4o]
    end
```

## 9. Installation & Running
*(See [README.md](./README.md) for Quick Start)*

## 10. Server Configuration

**Local:**
- Run `app.py` directly or via a debugger.
- Use `ngrok` to expose localhost for Webhooks if testing Inbound calls.

### 10.1. Webhook & Callback Setup (Critical)

To receive real-time call updates (e.g., when a room starts/ends), you must configure the LiveKit Webhook.

**1. LiveKit Dashboard:**
- Go to [LiveKit Dashboard > Settings > Webhooks](https://cloud.livekit.io/).
- Add a new Webhook URL: `https://<your-backend-domain>/api/lk_webhook`
- Select **"Room Started"** and **"Room Finished"** events.

**2. Agent API Callback (`BACKEND_BASE_URL`):**
- The Voice Agent communicates with your backend to save call logs and status (e.g., "Answered", "Voicemail").
- Ensure `BACKEND_BASE_URL` in `.env.local` points to your public backend URL (e.g., `https://api.yourdomain.com` or `https://xxxx.ngrok-free.app`).

**Server (Production with Domain):**
1. **Reverse Proxy**: Set up **Nginx** to forward requests from `https://api.yourdomain.com` to `http://localhost:5001`.
2. **Process Management**: Use **Systemd** or **Supervisor** to keep `app.py` and `campaign_worker.py` running.
3. **SSL**: Use **Certbot (Let's Encrypt)** for HTTPS.
4. **CORS**: Ensure `config.py` or Nginx allows requests from your frontend domain.

## 11. Twilio Usage & Processes

The backend automates Twilio SIP Trunk creation to simplify setup.
1. **User Request**: User hits "Configure Twilio" in Dashboard.
2. **Backend Action (`app.py`, `trunk_service.py`)**:
   - Validates Twilio credentials.
   - Creates a **SIP Trunk** on Twilio.
   - Configures **Origination URI** to point to LiveKit (`sip.livekit.cloud`).
   - Creates **Credentials List** (Username/Password) for authentication.
   - Updates `twilio_configs` table in DB with Trunk SID.
3. **Result**: The user gets a ready-to-use phone number that routes calls to the LiveKit Agent.

## 12. Billing Mechanism

The system tracks usage and deducts credits in near real-time.
1. **Credit Purchase**: Users buy credits via Stripe (simulated in `/api/users/<id>/credits`).
2. **Rate Definition**: Call costs are defined in `Config` (e.g., $0.05/min).
3. **Tracking**:
   - **Start**: `sync_to_backend` is called when a call starts (logs `start_time`).
   - **End**: `sync_to_backend` is called on hangup (calculates duration).
4. **Deduction**:
   - `Cost = Duration (min) * Rate`.
   - `User Balance = User Balance - Cost`.
   - `CallLog` is updated with `cost` and `duration`.

## 13. Operation Flows

**A. Outbound Campaign Call:**
1.  **Start:** User changes Campaign Status to "In Progress".
2.  **Notifier:** Database Trigger (via `commands.sql`) fires -> `postgresql_notifier` sending signal to `campaign_worker.py`.
3.  **Dialing:** Worker grabs phone numbers and calls `LiveKitAPI.sip.create_sip_participant()`.
4.  **Connect:** When user picks up, LiveKit triggers `agent_dispatch` to join the Agent to the room.

**B. RAG (Knowledge Base) Query:**
1. **User** asks a question.
2. **Agent** detects intent and calls `query_knowledge_base` tool.
3. **Flow:** 
    - Original PDF -> **Cloudinary** (Raw Storage).
    - Embeddings -> **Qdrant** (Vector Search).
4. **Result:** Tool searches Qdrant for matching chunks (filtered by `agent_id`) and returns context to LLM.

## 14. Types of Calls & Flows

| Type | Flow Description |
|---|---|
| **Web Call** | **Microphone -> Browser -> LiveKit -> Agent.**<br>Uses WebRTC. Dispatch triggered via API `/api/agents/.../test-call`. Best for free testing. |
| **Test Call** | **Agent Dialing -> SIP -> Twilio -> Your Phone.**<br>Single simulated outbound call. Uses SIP Trunk but triggered manually via API. Deducts credits. |
| **Outbound** | **Campaign Worker -> SIP -> Twilio -> Customer Phone.**<br>Mass automated dialing. Triggered by Database Notification. Deducts credits. |
| **Inbound** | **Customer Phone -> Twilio -> SIP -> LiveKit -> Agent.**<br>Twilio forwards the incoming call to LiveKit via "Origination URI". LiveKit sees the destination number, finds the matching Dispatch Rule, and wakes up the Agent. Deducts credits. |

## 15. Command Line Interface (CLI)

The LiveKit CLI (`lk`) is essential for debugging and managing your LiveKit server and SIP resources locally. Install it via `brew install livekit-cli` (macOS) or `curl -sSL https://get.livekit.io/cli | bash` (Linux).

### 15.1. Useful Debugging Commands

**1. Create Access Token (for manual room joining):**
```bash
lk token create \
  --api-key <your_api_key> --api-secret <your_api_secret> \
  --join --room "test-room" --identity "admin-user" --valid-for 24h
```

**2. List Active Rooms:**
```bash
lk room list --url <livekit_url> --api-key ... --api-secret ...
```

**3. List Connected Participants in a Room:**
```bash
lk room list-participants --room "test-room"
```

**4. Check SIP Trunks (Inbound):**
```bash
lk sip inbound list
```

**5. Check SIP Dispatch Rules:**
```bash
lk sip dispatch list
```

**6. Simulate SIP Call (requires SIP CLI tool setup):**
Not directly via `lk` CLI, but you can inspect SIP traffic using `tcpdump` or dedicated SIP logs in the LiveKit Cloud dashboard.



### 15.2. Agent Management CLI (Cloud / Local)

These commands are used when deploying your agent to LiveKit Cloud. For full details, see the [Official Documentation](https://docs.livekit.io/deploy/agents/start/).

**1. Authentication:**
```bash
lk cloud auth
```
*Opens browser to link your LiveKit Cloud project.*

**2. Create & Deploy (First Time):**
```bash
lk agent create
```
*Registers your agent, creates `livekit.toml` / `Dockerfile`, and deploys the first version.*

**3. Deploy New Version (Updates):**
```bash
lk agent deploy
```
*Builds and deploys code changes to an existing agent.*

**4. Check Status & List Agents:**
```bash
lk agent list
# OR
lk agent status
```

**5. View Real-Time Logs:**
```bash
lk agent logs
```
*Streams live logs from the running agent instance.*

---
## 16. Footer
**Made with ❤️ by the Alexor Team**

**Open Source Contribution:** We welcome pull requests! Please ensure you update the documentation if you change any core logic.

**Last Updated**: February 13, 2026 | **Version**: 1.0.0
