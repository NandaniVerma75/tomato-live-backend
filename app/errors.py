class APIError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        self.message = message

def require(condition, status, code, message):
    if not condition:
        raise APIError(status, code, message)
