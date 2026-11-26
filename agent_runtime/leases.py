"""Compatibility import. Session leases live in the resources package."""
from .resources.leases import SessionLeaseRegistry

__all__ = ["SessionLeaseRegistry"]
