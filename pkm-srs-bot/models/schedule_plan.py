"""Pydantic model for the evening time-slot plan."""

from pydantic import BaseModel


class ScheduledSlot(BaseModel):
    note_name: str
    reminder_time: str  # HH:MM format


class DailySchedulePlan(BaseModel):
    slots: list[ScheduledSlot]
    reasoning: str = ""
