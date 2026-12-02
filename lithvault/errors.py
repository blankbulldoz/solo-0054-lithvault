class VaultError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Missing(VaultError):
    def __init__(self, message):
        super().__init__(message, 404)


class Conflict(VaultError):
    def __init__(self, message):
        super().__init__(message, 409)


class Unavailable(VaultError):
    def __init__(self, message):
        super().__init__(message, 503)
