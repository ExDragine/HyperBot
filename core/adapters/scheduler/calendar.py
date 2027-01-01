"""Fixed, non-editable system broadcast windows owned by the QQ host."""
from datetime import datetime

from core.application.tasks.state import OneShotWindow
from core.timeutil import SHANGHAI

JOB_ID = "new_year_2027"
MIDNIGHT = datetime(2027, 1, 1, tzinfo=SHANGHAI)
GRACE_SECONDS = 30
WINDOW = OneShotWindow(MIDNIGHT.timestamp(), MIDNIGHT.timestamp() + GRACE_SECONDS)
