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

``install()`` is total: it never raises. The application tier, when it
imports, owns the install and its degradation; when it is unavailable or
raises, this guard falls back to the direct guarded install, which may
still succeed. A missing or broken truststore, a stripped or misbuilt API,
or a callable that rejects the call ends at OpenSSL's defaults with a
warning naming the underlying error; a broken application tree falls back
to that same guard and the warning names the underlying error. The staged
runtime that ships pm/ without the application package logs at DEBUG
because there is no application installer to blame.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


def install() -> bool:
    """Install the platform trust store. True when truststore is in force.

    Never raises. The application tier (``agent.ssl_verify.install_truststore``)
    owns the install whenever it imports and returns a verdict: a False from it
    is returned as-is, with no fallback and no second warning here — the shipped
    application tier has already logged its own reason. Only when that callable
    is missing, raises, or the application package cannot be imported does this
    module fall back to the direct guarded install, and the warning (when there
    is one) names the underlying error. The result is True when injection took
    effect through either tier, and False when the chosen tier declined or the
    direct guard found no usable truststore.

    The caller continues on OpenSSL's default trust paths, where certificate
    verification still runs — only OS-only roots (a corporate MDM root, say)
    stop verifying.

    The one quiet case is a staged runtime that ships pm/ without the
    application package at all: that absence is logged at DEBUG, because
    there is no application installer to blame. A broken application tree —
    an optional dependency missing at module scope, say — is logged at
    WARNING, since it is a real fault.
    """
    try:
        from agent import ssl_verify as _ssl_verify
    except ImportError as exc:
        # A staged runtime ships only pm/: the application package itself is
        # absent and there is no installer to defer to — expected, stay quiet.
        # But a broken application tree also raises ImportError when an
        # optional dependency is missing at module scope, for a *different*
        # module; that is a real fault and must be loud, not silent.
        if (
            isinstance(exc, ModuleNotFoundError)
            and getattr(exc, "name", None) == "agent"
        ):
            logger.debug(
                "staged runtime without the application trust installer (%s); "
                "using the direct guard",
                exc,
            )
        else:
            logger.warning(
                "application trust installer is broken (%s); using the direct guard",
                exc,
            )
        return _install_directly()
    except Exception as exc:
        # The application tree exists but raises for a non-import reason (a
        # broken extension, say). A worker must not pay for it: fall back and
        # say so loudly.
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
    """Guarded injection fallback when the application tier is missing or unavailable."""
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
