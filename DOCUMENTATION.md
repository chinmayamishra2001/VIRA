# VIRA Architecture & System Documentation (tadesina branch)

## Overview
This repository contains **VIRA** (Virtual IT & Operations Assistant), an AI agent built to streamline IT support ticketing, corporate email/calendar management, SharePoint knowledge lookup, and workflow automations.

## System Architecture
1. **Messaging Integration**: Handles inbound user queries from Microsoft Teams and web client interfaces.
2. **LLM Orchestration (`llm.py`)**: Uses Google Gemini to process natural language, maintain context, and route function calls.
3. **Turn Handler & Memory (`turn.py`, `clients.py`)**: Manages conversation history, permissions, and tool execution.
4. **Feature Modules & Services**:
   - **Freshservice Ticketing**: Automated Incident/Service Request creation and approval management.
   - **M365 & Outlook Services**: Mailbox summaries, automatic replies, calendar event scheduling, and approvals.
   - **SharePoint Knowledge Base**: Azure AI Search index query engine with security trimming.
   - **Asset & Account Management**: Asset lookup, request classification, and email account provisioning forms.

## Key Files & Modules
- `app.py`: Entry point for server initialization and webhook listeners.
- `bot.py`: Main bot logic handling activity handlers and conversation turns.
- `config.py`: Centralized environment configurations, API keys, and endpoints.
- `prompts.py`: System instructions, taxonomy mappings, and prompt templates.
- `llm.py`: Interface for Gemini API integration and tool JSON schema formatting.

## Maintenance & Operations
For support, updates, or feature additions, refer to the development guidelines or contact the ICT workspace management team.