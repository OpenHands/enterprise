"""Brokered GitLab access for interactive sandboxes (OHE-4328).

A sandbox launched in ``brokered`` GitLab mode never holds a GitLab token.
Its git reaches one exact private project through a project-scoped Git Smart
HTTP relay (``server.routes.gitlab_relay``), authenticated by an opaque lease
the relay binds, on every request, to the sandbox's current runtime-pinned pod.
"""
