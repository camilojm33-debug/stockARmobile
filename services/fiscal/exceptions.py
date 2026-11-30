class FiscalError(Exception):
    """Base class for controlled fiscal gateway errors."""


class FiscalConfigurationError(FiscalError):
    """Required fiscal integration configuration is missing or invalid."""


class FiscalCredentialError(FiscalError):
    """A certificate, key, or credential cannot be used safely."""


class FiscalAuthorizationError(FiscalError):
    """ARCA rejected or could not process a fiscal authorization request."""


class FiscalAuthorizationUnknown(FiscalAuthorizationError):
    """The remote result is ambiguous; reconciliation is required before retry."""


class FiscalTenantError(FiscalError):
    """The requested fiscal resource does not belong to the active tenant."""


class FiscalTransportError(FiscalError):
    """The ARCA endpoint could not be reached or returned an invalid response."""
