class VaultError(Exception):
    def __init__(self, message, status=400, code=None, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


class Missing(VaultError):
    def __init__(self, message):
        super().__init__(message, 404)


class Conflict(VaultError):
    def __init__(self, message, code=None, details=None):
        super().__init__(message, 409, code, details)


class Unavailable(VaultError):
    def __init__(self, message):
        super().__init__(message, 503)
