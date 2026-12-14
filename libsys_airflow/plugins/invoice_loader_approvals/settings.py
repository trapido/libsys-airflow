"""
Settings for this plugin. Each one is read from an environment variable first, then from
an Airflow Variable, so the same names work in Airflow and in a terminal when debugging.

    ANTHROPIC_API_KEY          (required for PDFs) the key from university IT: the
                               Stanford AI API Gateway key, or a direct Anthropic key
    INVOICE_CLAUDE_BASE_URL    default "https://aiapi-prod.stanford.edu", Stanford's AI API
                               Gateway, which passes Anthropic's Messages API through and
                               takes the key as "Authorization: Bearer". For a direct
                               Anthropic key, set "https://api.anthropic.com".
    INVOICE_CLAUDE_MODEL       default "claude-sonnet-5-5" (the model the gateway key can use)
    INVOICE_CLAUDE_EFFORT      default "medium"; low | medium | high; "none" leaves it unset
    INVOICE_CLAUDE_MAX_TOKENS  default 32000; room for the answer plus any thinking
"""

import os

DEFAULTS = {
    "INVOICE_CLAUDE_BASE_URL": "https://aiapi-prod.stanford.edu",
    "INVOICE_CLAUDE_MODEL": "claude-sonnet-5-5",
    "INVOICE_CLAUDE_EFFORT": "medium",
    "INVOICE_CLAUDE_MAX_TOKENS": "32000",
}


def get_setting(name: str, default: str | None = None) -> str | None:
    """Environment variable, then Airflow Variable, then `default`, then DEFAULTS."""
    value = os.environ.get(name)
    if not value:
        try:
            from airflow.sdk import Variable

            value = Variable.get(name, None)
        except Exception:  # no Airflow database in a plain terminal: use the fallbacks
            value = None
    return value or default or DEFAULTS.get(name)
