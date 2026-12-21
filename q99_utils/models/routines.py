from enum import StrEnum


class Notify(StrEnum):
    """What of a routine's runs reaches the person who holds it as a notification."""
    NEVER = "never"
    FAILED = "failed"
    ALWAYS = "always"


class OnFailure(StrEnum):
    """What a routine does when a run fails: try it again or skip to the next one."""
    RETRY = "retry"
    SKIP = "skip"


__all__ = ["Notify", "OnFailure"]
