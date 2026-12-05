class AppError(Exception):
    def __init__(self, code, message, status=400, details=None, retryable=False, uncertain=False):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details
        self.retryable = retryable
        self.uncertain = uncertain

    def public(self):
        result = {"code": self.code, "message": self.message,
                  "retryable": self.retryable, "uncertain": self.uncertain}
        if self.details is not None:
            result["details"] = self.details
        return result
