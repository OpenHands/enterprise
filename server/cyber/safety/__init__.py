"""Everything that decides whether a security test may run, and against what.

The rules live here, in one place, and are enforced on the server and in the
scope gateway. Nothing in this package depends on an agent following
instructions, and every check that cannot be completed refuses.
"""
