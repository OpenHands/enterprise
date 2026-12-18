"""Proxy secret delivery: a secret's value stays out of the sandbox.

The sandbox gets a placeholder, and an egress proxy (Iron Proxy in managed
mode) swaps it for the value on requests to the secret's approved hosts. This
package is the proxy's control plane: it mints the placeholders and serves the
config the proxy polls.
"""
