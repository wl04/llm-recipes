"""Compatibility evidence shared by the runtime release resolvers."""


class IncompatibleRelease(ValueError):
    """The candidate's parsed source fails a known runtime constraint."""
