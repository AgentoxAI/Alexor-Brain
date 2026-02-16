# Agentox Alexor Backend

<div align="center">
    <img src="static/images/alexor_logo_bg.png" alt="Alexor Logo" width="400"/>
    <br/>
    <b>AI Voice Agent Platform - Backend Core</b>
</div>

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Python](https://img.shields.io/badge/Python-3.11+-blue.svg)](https://www.python.org/downloads/)
[![Flask](https://img.shields.io/badge/Flask-3.0.0-green.svg)](https://flask.palletsprojects.com/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16+-blue.svg)](https://www.postgresql.org/)
[![LiveKit](https://img.shields.io/badge/LiveKit-SDK-purple.svg)](https://livekit.io/)

<div align="center">
  <table>
    <tr>
      <td bgcolor="#f6f8fa" align="center">
        <a href="https://agentox.ai"><strong>Agentox AI</strong></a>
      </td>
      <td bgcolor="#f6f8fa" align="center">
        <a href="https://alexor.store"><strong>LIVE Alexor</strong></a>
      </td>
    </tr>
  </table>
</div>



The Backend Core for Agentox Alexor handles voice agent orchestration, campaign management, database operations, and integrations with external services like Twilio, LiveKit, Google Calendar, and Zoho CRM.

## ✨ Features

- **🗣️ Real-time Voice AI**: Powered by **LiveKit** and **OpenAI GPT-4o**.
- **📞 Automated SIP Trunking**: Zero-touch provisioning with **Twilio**.
- **🧠 Semantic RAG**: Knowledge base using **Qdrant** (Vector DB) and **Cloudinary** (Raw Storage).
- **📅 Smart Calendar**: Integration with **Google Calendar** (OAuth2) for automated booking.
- **💼 CRM Integration**: Real-time Lead capture in **Zoho CRM**.
- **🚀 Scalable Architecture**: Separate Campaign Worker and API services.

## 🏗️ Architecture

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
        PLUGINS["Plugins: Zoho / Calendar"]:::ai
    end

    %% Connections
    USER -->|REST API / HTTPS| APP
    WEBR -->|WebRTC Audio| LK
    
    APP -->|Read/Write| DB
    APP -->|Vector Search| QDRAN
    APP -->|File Upload| CLOUD
    
    WORKER -->|Polls| DB
    WORKER -->|SIP Dispatch| LK
    
    DB -.->|"NOTIFY campaign_updates"| WORKER

    LK <-->|SIP Signaling| TRUNK
    TRUNK <-->|Voice| PSTN

    AGENT <-->|WebSocket| LK
    AGENT -->|Context / Tools| APP
    AGENT -->|Inference| LLM
    AGENT -->|Integrations| PLUGINS
    AGENT -->|Retrieve Context| QDRAN
```

## 🚀 Getting Started

We have separated the detailed setup instructions for clarity.

- **[Installation & Quick Start](./QUICK_START.md)**: Step-by-step guide to run the server locally.

## 📚 Documentation Status

- [x] **[Quick Start Guide](./QUICK_START.md)** - Basic setup and running instructions.
- [x] **[Complete Backend Documentation](./BACKEND_DOCUMENTATION.md)** - Detailed Architecture, API Reference, LiveKit, Billing, Operation Flows, and **Deployment Guide**.

---

**Made with ❤️ by the Alexor Team**

**Last Updated**: February 13, 2026 | **Version**: 1.0.0
