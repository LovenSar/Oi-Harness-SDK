"""Compatibility import for the model adapter moved to ``adapters.model``."""

import sys

from adapters.model import openai_chat as _implementation

# Keep the module's identity, including private transport hooks and ContextVars,
# so existing callers and patches use the same implementation and state.
sys.modules[__name__] = _implementation
