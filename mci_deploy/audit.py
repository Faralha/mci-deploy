import json
import os
import time


class Audit:
    """One JSON line per engine action in <log_dir>/audit.log."""

    def __init__(self, log_dir, clock=time.time):
        self.path = os.path.join(log_dir, "audit.log")
        self.clock = clock

    def record(self, **fields):
        fields = {"time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())), **fields}
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(fields, sort_keys=True) + "\n")
