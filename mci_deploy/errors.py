class MciError(Exception):
    """An expected failure. The CLI prints the message without a traceback."""


class ManifestError(MciError):
    def __init__(self, problems):
        self.problems = list(problems)
        lines = "\n".join(f"  - {p}" for p in self.problems)
        super().__init__(f"mci.yml is not valid:\n{lines}")
