"""Small offline capability map, not a provider catalogue or a model availability claim.

Unknown LiteLLM families remain configurable but cannot execute in this adapter.
Never call SDK discovery here: some provider resolvers initiate OAuth or read secrets.
"""

GENERIC_ROUTES = {
    "typesafe": {"base": "https://api.typesafe.ai", "modes": ("systemone",)},
    "openai": {"base": "https://api.openai.com/v1", "modes": ("completion", "systemone")},
    "openrouter": {"base": "https://openrouter.ai/api/v1", "modes": ("completion", "systemone")},
    "gemini": {"base": "https://generativelanguage.googleapis.com", "modes": ("completion", "systemone")},
    "anthropic": {"base": "https://api.anthropic.com", "modes": ("completion",)},
    "mistral": {"base": "https://api.mistral.ai/v1", "modes": ("completion",)},
    "groq": {"base": "https://api.groq.com/openai/v1", "modes": ("completion",)},
}


def generic_route(model):
    family, _, name = model.partition("/")
    return family, name, GENERIC_ROUTES.get(family)
