"""A fact that the available original cannot establish."""


class UnknownFact(Exception):
    """The native source does not establish the required fact."""

    def __init__(self, message, *, questions=(), evaluation=None):
        super().__init__(message)
        self.questions = list(questions)
        self.evaluation = evaluation
