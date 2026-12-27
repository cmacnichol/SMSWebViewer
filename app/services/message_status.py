"""Whether a message was received, sent or neither, in the words that the page, the exports and the AI tools use."""

# Android's numbers. They are the same for texts and picture messages, except that only texts can be queued (6).
_STATUS = {1: "Received", 2: "Sent", 3: "Draft", 4: "Not sent", 5: "Failed", 6: "Not sent"}


def message_status(message_type: int) -> str:
    """The status for the `type` of an SMS or the `msg_box` of an MMS."""
    return _STATUS.get(message_type, "Unknown status")
