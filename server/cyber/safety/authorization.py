"""The confirmation a person gives before the first security test of a domain.

The wording is shown by the client. The server records who confirmed, when,
for which hostname, and which wording: ``AUTHORIZATION_TEXT_VERSION`` changes
whenever the wording does, and a confirmation of an older wording no longer
counts.
"""

# The wording has not had legal review. Cyber must not be offered outside the
# team before it has, and the version changes when it does.
AUTHORIZATION_TEXT_VERSION = '2027-01-draft'
