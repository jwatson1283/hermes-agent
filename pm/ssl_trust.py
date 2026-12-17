"""Platform TLS trust for the PM runtime.

Every PM entry point installs the platform trust store once, before any HTTPS
client is built. ``truststore`` is optional here: a runtime with a stripped,
misbuilt, or older-than-0.6.0 truststore imports but has no
``inject_into_ssl``, and the PM worker must still answer requests. Such a build
degrades to OpenSSL's default trust paths — certificate verification still
runs, it just cannot see roots only the OS store knows.

Two tiers: when the application tree (``agent/ssl_verify.py``) is importable —
every normal launch and worker — its guarded installer owns this, so there is one
implementation of the degradation and one warning. A staged PM tree ships only
``pm/``, so the direct guarded call is the fallback there.

``install()`` is total: it never raises. Missing package, a stripped or misbuilt
API, a callable that rejects the call, and even a broken application tree all
log a warning naming the underlying error and fall back to OpenSSL's defaults.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def install() -> bool:
    """Install the platform trust store. True when truststore is in force.

    Never raises. On any failure — an import error, a truststore package that
    fails while loading, a stripped/misbuilt API, a callable that rejects the
    call, or an application installer that itself blows up — it logs a warning
    with the underlying error and returns False; the caller continues on
    OpenSSL's default trust paths, where certificate verification still runs —
    only OS-only roots (a corporate MDM root, say) stop verifying.
    """
    try:
        from agent import ssl_verify as _ssl_verify
    except ImportError as exc:
        # Staged runtime: only the pm tree is on the path, so there is no
        # application installer to defer to. Expected — stay quiet.
        logger.debug(
            "application trust installer unavailable (%s); using the direct guard",
            exc,
        )
        return _install_directly()
    except Exception as exc:
        # The application tree exists but is broken for an unrelated reason
        # (bad import, missing optional dependency at module scope). A worker
        # must not pay for it: fall back and say so loudly.
        logger.warning(
            "application trust installer is broken (%s); using the direct guard",
            exc,
        )
        return _install_directly()

    _install = getattr(_ssl_verify, "install_truststore", None)
    if _install is None:  # pragma: no cover - agent/ssl_verify always defines it
        return _install_directly()

    try:
        return bool(_install())
    except Exception as exc:
        # The application installer raised instead of degrading (for example a
        # truststore whose inject_into_ssl raises a non-API error). Fall back
        # to the direct guarded install rather than let it take the worker down.
        logger.warning(
            "application trust installer failed (%s); trying the direct guarded install",
            exc,
        )
        return _install_directly()


def _install_directly() -> bool:
    """Guarded injection for trees that ship ``pm/`` without ``agent/``."""
    try:
        import truststore
    except Exception as exc:
        # A package that fails while loading — a truncated wheel, a broken
        # extension — is not an ImportError, but it is still "no usable
        # truststore". Let it degrade instead of taking the entry point down.
        logger.warning(
            "truststore unavailable or unusable (%s); falling back to OpenSSL's "
            "default trust paths. Certificates trusted only by the OS store — "
            "a corporate root, for instance — will not verify.",
            exc,
        )
        return False

    version = getattr(truststore, "__version__", "unknown")
    inject = getattr(truststore, "inject_into_ssl", None)
    if inject is None:
        logger.warning(
            "truststore has no inject_into_ssl (stripped, misbuilt, or older "
            "than 0.6.0; version %s); falling back to OpenSSL's default trust "
            "paths. Certificates trusted only by the OS store — a corporate "
            "root, for instance — will not verify.",
            version,
        )
        return False

    try:
        inject()
    except Exception as exc:
        logger.warning(
            "truststore injection failed (version %s: %s); falling back to "
            "OpenSSL's default trust paths. Certificates trusted only by the OS "
            "store — a corporate root, for instance — will not verify.",
            version,
            exc,
        )
        return False
    return True