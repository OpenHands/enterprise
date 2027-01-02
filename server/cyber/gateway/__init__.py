"""The scope gateway: the only way out of a security test's sandbox.

The sandbox of a security test may connect to this process and nowhere else
(its egress group's network policy). Every request it sends arrives here, and
the gateway decides each one:

- the test it belongs to, by a credential only that test's sandbox was given,
  sent from that sandbox's own pod;
- still running (a stopped test is refused at once, and its open connections
  are closed);
- to the test's one verified hostname, on the web's own ports, at an address
  that is public (or, for a local test, on this machine's own networks);
- reading only: GET, HEAD or OPTIONS, also inside HTTPS, which the gateway
  opens to look;
- no faster than the test's request rate.

Everything else is refused, and so is everything that cannot be decided.
``policy`` holds the rules; ``addon`` applies them inside mitmproxy.
"""
