"""The TLS settings VIRA uses for its AI (Gemini) calls.

Normal certificate checking against this computer's trusted certificates. Python 3.13 also rejects certificates that miss
a "critical" marking, which some company networks' inspection certificates do (the error: "Basic Constraints of CA cert
not marked critical"); only that extra format check is relaxed. Once IT reissues the inspection certificate with the
marking, this can go back to the default."""
import ssl


def tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx
