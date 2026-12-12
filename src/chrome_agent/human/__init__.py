"""Human input for chrome-agent: motion and timing (motion.py) and a session
that sends them as trusted CDP Input events (session.py)."""

from .session import HumanError, HumanSession

__all__ = ["HumanSession", "HumanError"]
