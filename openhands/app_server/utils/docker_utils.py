from urllib.parse import urlparse, urlsplit, urlunparse

from openhands.app_server.utils.environment import is_running_in_docker


def replace_localhost_hostname_for_docker(
    url: str, replacement: str = 'host.docker.internal'
) -> str:
    """Replace localhost hostname in URL with the specified replacement when running in Docker.

    This function only performs the replacement when the code is running inside a Docker
    container. When not running in Docker, it returns the original URL unchanged.

    Only replaces the hostname if it's exactly 'localhost', preserving all other
    parts of the URL including port, path, query parameters, etc.

    Args:
        url: The URL to process
        replacement: The hostname to replace localhost with (default: 'host.docker.internal')

    Returns:
        URL with localhost hostname replaced if running in Docker and hostname is localhost,
        otherwise returns the original URL unchanged
    """
    if not is_running_in_docker():
        return url
    parsed = urlparse(url)
    if parsed.hostname == 'localhost':
        # Replace only the hostname part, preserving port and everything else
        netloc = parsed.netloc.replace('localhost', replacement, 1)
        return urlunparse(parsed._replace(netloc=netloc))
    return url


def replace_url_origin(
    url: str, url_pattern: str, internal_url: str | None
) -> str | None:
    """``url`` with ``internal_url`` in place of the origin of ``url_pattern``.

    None when there is no ``internal_url``, or ``url`` has another origin.
    """
    if not internal_url:
        return None
    pattern = urlsplit(url_pattern)
    public_origin = f'{pattern.scheme}://{pattern.netloc}'
    if url != public_origin and not url.startswith(f'{public_origin}/'):
        return None
    return internal_url.rstrip('/') + url[len(public_origin) :]


def sandbox_url_for_app_server(url: str) -> str:
    """Return the URL the app server uses to reach a sandbox URL.

    Sandbox URLs carry the public address that browsers use. A sandbox service
    with an internal URL (SANDBOX_INTERNAL_URL,
    OPENSANDBOX_SANDBOX_INTERNAL_URL) replaces it. Otherwise a localhost URL goes
    to host.docker.internal.
    """
    # The config imports the sandbox services, which import this module.
    from openhands.app_server.config import get_global_config

    for provider in get_global_config().sandbox_providers:
        internal_url = provider.internal_sandbox_url(url)
        if internal_url is not None:
            return internal_url
    return replace_localhost_hostname_for_docker(url)
