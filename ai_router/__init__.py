"""VIRA's AI router: answers each request with the model best suited to it, across Anthropic Claude, OpenAI,
Google Gemini and Amazon Bedrock, and fails over to the next model when a provider is down.

Built into VIRA from BQUBE-AI/llm-router-mcp (commit ad1f5e6) as an integration, not an MCP server:
  heuristics.py, config.py, router.toml   copied unchanged (rating rules, settings, model catalogue + a VIRA failover model)
  classifier.py, router.py                adapted: conversations instead of single prompts, min/max level
  providers/                              official SDKs for Claude and OpenAI, VIRA's own HTTPS call for Gemini, boto3 for
                                          Bedrock; all use VIRA's TLS settings (net_tls)
  service.py                              the shared router, usage counters, dbo.AIRouterCalls log, status and preview
Settings: LLM_ROUTER=on|off (default on), LLM_ROUTER_STRATEGY, LLM_ROUTER_PREFER, LLM_ROUTER_CONFIG, and each
provider's own credentials (ANTHROPIC_API_KEY, OPENAI_API_KEY, GEMINI_API_KEY, AWS credentials for Bedrock).
"""

from .service import complete, enabled, get_router, preview, stats, status

__all__ = ["complete", "enabled", "get_router", "preview", "stats", "status"]
