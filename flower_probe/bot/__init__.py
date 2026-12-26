"""Telegram presentation and interaction flows. The backend owns persistent state."""

import asyncio

from .interactions import Interactions
from .management import Management
from .panels import Panels
from .results import ProbePresentation
from .weekly import WeeklyReport


class Bot(Interactions, Management, Panels, ProbePresentation, WeeklyReport):
    def __init__(self, core):
        self.core = core
        self.pending = None
        self.bot_username = None
        self.group_commands_lock = asyncio.Lock()
        self.pending_group_sync = set()
