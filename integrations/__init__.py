"""
integrations — JARVIS's Universal Integration Manager.

Five separate things, kept separate on purpose:
    1. native actions        actions/*.py (unchanged, discovered by core/action_loader.py)
    2. custom Python plugins plugins/*.py (unchanged, core/plugin_loader.py; listed under Developer Tools)
    3. service connectors    integrations/connectors/*.py: Gmail, Outlook, Telegram, GitHub, WhatsApp ...
    4. AI model providers    core/providers/ + core/llm_router.py (keys stay in Settings → API Key & Setup)
    5. MCP servers           integrations/mcp_client.py (each one a connector that must be approved first)

    credential_vault.py      secrets encrypted with Windows DPAPI, never in config files or logs
    oauth_manager.py         OAuth 2.0 + PKCE + state for Google and Microsoft
    base_connector.py        the interface every connector implements
    integration_registry.py  discovery, status, tool declarations for the models, execution
    connection_manager.py    connect / disconnect / test from any thread, with UI notifications
    health_monitor.py        re-tests connected services every so often (never connects anything by itself)
"""
