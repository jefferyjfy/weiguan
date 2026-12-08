"""Per-investigation memory, held in RAM for one task."""
from typing import TypedDict

class Investigation(TypedDict, total=False):
    history: list
    trace: list
    turn: int
    repair_turn: int
    response: object
    call: object
    result: dict
