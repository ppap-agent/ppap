"""Translate unresolved original observations for existing source-checker callers."""


class UnknownFact(Exception):
    """The native source does not establish the required fact."""

    def __init__(self, message, *, questions=(), evaluation=None):
        super().__init__(message)
        self.questions = list(questions)
        self.evaluation = evaluation


class MissingFact(Exception):
    """An observed complete structure lacks a required literal fact."""

    def __init__(self, message, *, need=None):
        super().__init__(message)
        self.need = need
