class VaultError(Exception):
    def __init__(self, message, status=400, details=None):
        super().__init__(message)
        self.status = status
        self.details = details


class Missing(VaultError):
    def __init__(self, message, details=None):
        super().__init__(message, 404, details)


class Conflict(VaultError):
    def __init__(self, message, details=None):
        super().__init__(message, 409, details)


class Unavailable(VaultError):
    def __init__(self, message, details=None):
        super().__init__(message, 503, details)
