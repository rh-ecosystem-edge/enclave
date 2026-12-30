"""Exceptions raised by the :mod:`enclave.version` package.

All of them derive from :class:`VersionError`, so callers such as the CLI can
handle every versioning failure in one place.
"""


class VersionError(Exception):
    """Base exception for versioning and installation history failures."""


class ReleaseLineError(VersionError):
    """Raised when the release line cannot be determined from the defaults."""


class HistoryError(VersionError):
    """Raised when the installation history cannot be read or written."""


class ClusterVersionError(VersionError):
    """Raised when the cluster's OpenShift version cannot be determined."""


class UpgradePolicyError(VersionError):
    """Raised when the upgrade-path policy cannot be loaded or applied."""
