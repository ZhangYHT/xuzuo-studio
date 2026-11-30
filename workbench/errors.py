class DomainError(ValueError):
    def __init__(self, message, code="invalid", status=422, field=None, *, details=None):
        super().__init__(message)
        self.code, self.status, self.field = code, status, field
        self.details = details or {}
