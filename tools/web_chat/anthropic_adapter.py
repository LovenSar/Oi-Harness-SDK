"""Compatibility import for the model adapter moved to ``adapters.model``."""

import sys

from adapters.model import anthropic_messages as _implementation

# The old import path and the new one must share the same module state.
sys.modules[__name__] = _implementation
