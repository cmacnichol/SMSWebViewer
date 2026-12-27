"""What happened with a call, in the words that the page and the AI tools use."""

# Android's numbers, which the backup app copies. It calls number 6 "Refused List".
CALL_STATUSES = {
    1: "Incoming",
    2: "Outgoing",
    3: "Missed",
    4: "Voicemail",
    5: "Rejected",
    6: "Blocked",
    7: "Answered elsewhere",  # on another device with the same number
}
UNKNOWN = "Unknown"


def call_status(call_type: int) -> str:
    """The status for the `type` of a call."""
    return CALL_STATUSES.get(call_type, UNKNOWN)
