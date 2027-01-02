from __future__ import annotations

from types import MappingProxyType

from jinja2 import Environment, FileSystemLoader
from pydantic import SecretStr

from integrations.bitbucket_data_center.bitbucket_dc_service_account import (
    bitbucket_dc_posting_service,
)
from integrations.bitbucket_data_center.bitbucket_dc_view import (
    BitbucketDCFactory,
    BitbucketDCInlinePRComment,
    BitbucketDCPRComment,
    BitbucketDCViewType,
    extract_actor_slug,
)
from integrations.manager import Manager
from integrations.models import Message, SourceType
from integrations.resolver_org_router import org_note_for_reply
from integrations.types import ResolverViewInterface
from integrations.utils import (
    CONVERSATION_URL,
    HOST_URL,
    OPENHANDS_RESOLVER_TEMPLATES_DIR,
    get_session_expired_message,
    get_usage_limit_message,
    get_user_not_found_message,
)
from integrations.v1_utils import get_saas_user_auth
from openhands.app_server.integrations.provider import ProviderToken, ProviderType
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.types import (
    LLMAuthenticationError,
    MissingSettingsError,
    SessionExpiredError,
)
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.constants import (
    BITBUCKET_DATA_CENTER_BOT_TOKEN,
    BITBUCKET_DATA_CENTER_BOT_USERNAME,
)
from server.auth.token_manager import TokenManager
from server.services.daily_sandbox_quota_service import DailySandboxLimitReached
from storage.bitbucket_dc_webhook_store import BitbucketDCWebhookStore


class BitbucketDCManager(Manager[BitbucketDCViewType]):
    """Resolver manager for Bitbucket Data Center webhook events."""

    def __init__(
        self,
        token_manager: TokenManager,
        data_collector: None = None,
    ) -> None:
        self.token_manager = token_manager
        self.webhook_store = BitbucketDCWebhookStore()
        self.jinja_env = Environment(
            loader=FileSystemLoader(
                OPENHANDS_RESOLVER_TEMPLATES_DIR + 'bitbucket_data_center'
            )
        )

    def _confirm_incoming_source_type(self, message: Message) -> None:
        if message.source != SourceType.BITBUCKET_DATA_CENTER:
            raise ValueError(f'Unexpected message source {message.source}')

    @staticmethod
    def _extract_repo_identity(message: Message) -> tuple[str, str]:
        payload = message.message.get('payload') or {}
        pull_request = payload.get('pullRequest') or {}
        repository = (pull_request.get('toRef') or {}).get('repository') or {}
        project = repository.get('project') or {}
        return project.get('key') or '', repository.get('slug') or ''

    async def _commenter_has_write_access(
        self, message: Message, installer_user_id: str
    ) -> bool:
        """Check commenter permissions using the installer's Bitbucket DC token.

        The check confirms whether the commenter has ``REPO_WRITE`` or
        ``REPO_ADMIN`` permission on the PR's repository, mirroring the Cloud
        manager's installer-scoped check.
        """
        from integrations.bitbucket_data_center.bitbucket_dc_service import (
            SaaSBitbucketDCService,
        )

        project_key, repo_slug = self._extract_repo_identity(message)
        actor = (message.message.get('payload') or {}).get('actor') or {}
        actor_slug = extract_actor_slug(actor)
        if not actor_slug:
            return False

        installer_service = SaaSBitbucketDCService(external_auth_id=installer_user_id)
        try:
            return await installer_service.user_has_write_access_for(
                project_key, repo_slug, actor_slug
            )
        except Exception:
            logger.warning(
                '[Bitbucket DC] permission check failed',
                extra={'project_key': project_key, 'repo_slug': repo_slug},
                exc_info=True,
            )
            return False

    def _posting_service(self):
        """Build the Bitbucket DC service used to POST comments/reactions.

        Always posts as the configured bot account -- mirroring the GitHub
        App's ``openhands[bot]`` identity. ``receive_message`` gates on the bot
        token, so this never falls back to a user token.

        This affects only who *posts*. The resolver job itself always runs with
        the invoking user's own token (see ``start_job``); the bot token is
        never used to create conversations or touch the repo.
        """
        return bitbucket_dc_posting_service()

    async def _add_eyes_reaction(
        self,
        message: Message,
        project_key: str,
        repo_slug: str,
    ) -> None:
        """Best-effort 👀 acknowledgement on the triggering PR comment.

        Mirrors ``GithubManager._add_reaction``: posted once we've decided
        the request will be acted on (permission check passed, mentioner
        resolved), before view construction or conversation creation. Posted
        as the bot account, like every other Bitbucket DC comment/reaction.

        Any failure here is logged at INFO and swallowed -- older BBDC
        installs return 404/400 on the reactions endpoint, and a missing
        acknowledgement must never block conversation creation.
        """
        payload = message.message.get('payload') or {}
        comment = payload.get('comment') or {}
        pull_request = payload.get('pullRequest') or {}
        comment_id = comment.get('id')
        pr_id = pull_request.get('id')
        if comment_id is None or pr_id is None:
            return

        try:
            service = self._posting_service()
            await service.add_comment_reaction(
                owner=project_key,
                repo_slug=repo_slug,
                pr_id=int(pr_id),
                comment_id=int(comment_id),
                emoticon='eyes',
            )
        except Exception:
            logger.info(
                '[Bitbucket DC] Could not add eyes reaction',
                extra={
                    'project_key': project_key,
                    'repo_slug': repo_slug,
                    'pr_id': pr_id,
                    'comment_id': comment_id,
                },
                exc_info=True,
            )

    async def _send_user_not_found_message(
        self,
        message: Message,
        installer_user_id: str,
        mentioner_slug: str | None,
    ) -> None:
        """Ask an unenrolled mentioner to sign up in a PR reply.

        The mentioner has no OHE account.  The reply is posted as the bot
        account (via ``send_message → _posting_service()``), like every other
        Bitbucket DC comment.  Best-effort: a failure here must not raise out
        of ``receive_message``.
        """
        try:
            view = await BitbucketDCFactory.create_bitbucket_dc_view_from_payload(
                message,
                keycloak_user_id=installer_user_id,
                installer_keycloak_user_id=installer_user_id,
            )
            await self.send_message(get_user_not_found_message(mentioner_slug), view)
        except Exception:
            logger.warning(
                '[Bitbucket DC] Failed to send user-not-found message',
                extra={'mentioner_slug': mentioner_slug},
                exc_info=True,
            )

    async def receive_message(self, message: Message) -> None:
        self._confirm_incoming_source_type(message)
        if not self.is_job_requested(message):
            return

        # The bot account is required as one unit: the token to post results, and
        # the username to skip the bot's own replies (below). With either missing
        # we'd risk re-firing the webhook on our own "@openhands" comment, so skip
        # the event -- like the Jira DC service-account gate.
        if not (BITBUCKET_DATA_CENTER_BOT_TOKEN and BITBUCKET_DATA_CENTER_BOT_USERNAME):
            logger.error(
                '[Bitbucket DC] BITBUCKET_DATA_CENTER_BOT_TOKEN and '
                'BITBUCKET_DATA_CENTER_BOT_USERNAME are both required; skipping event'
            )
            return

        # Skip events the bot account authored. The agent's reply is posted via
        # the bot PAT and can contain "@openhands"; without this guard it would
        # re-trigger a second job. Mirrors the Jira DC service-account guard;
        # BBDC's stable author id is the (lowercased) slug.
        actor = (message.message.get('payload') or {}).get('actor') or {}
        if (
            extract_actor_slug(actor).lower()
            == BITBUCKET_DATA_CENTER_BOT_USERNAME.lower()
        ):
            logger.info(
                '[Bitbucket DC] Ignoring event authored by the bot account',
                extra={'bot_username': BITBUCKET_DATA_CENTER_BOT_USERNAME},
            )
            return

        project_key, repo_slug = self._extract_repo_identity(message)
        installer_user_id = message.message.get('installer_user_id')
        if not installer_user_id:
            installer_user_id = await self.webhook_store.get_webhook_user_id(
                project_key=project_key, repo_slug=repo_slug
            )
        if not installer_user_id:
            logger.warning(
                '[Bitbucket DC] No installer recorded',
                extra={'project_key': project_key, 'repo_slug': repo_slug},
            )
            return

        if not await self._commenter_has_write_access(message, installer_user_id):
            payload = message.message.get('payload') or {}
            actor = payload.get('actor') or {}
            logger.info(
                '[Bitbucket DC] Actor lacks write access; ignoring.',
                extra={
                    'actor_display_name': actor.get('displayName', '?'),
                    'project_key': project_key,
                    'repo_slug': repo_slug,
                },
            )
            return

        # Mirror the GitHub resolver pattern: the job runs as the user who
        # @-mentioned us, not the webhook installer. Look up the mentioner
        # in Keycloak by their numeric BBDC user id; the installer
        # keycloak_user_id is carried alongside so the permission check and
        # webhook lifecycle calls can keep using the installer's elevated
        # token.
        #
        # NB: Keycloak's `bitbucket_data_center_id` attribute is populated by
        # the SSO id-mapper from the BBDC OIDC `sub` claim, which is the
        # numeric user id -- NOT the slug/username. So we must look up by
        # `actor['id']` (numeric), not by the slug; looking up by slug never
        # matches and silently falls back to the installer. The slug is kept
        # only for human-readable logging.
        payload = message.message.get('payload') or {}
        actor = payload.get('actor') or {}
        mentioner_slug = extract_actor_slug(actor)
        mentioner_idp_id = str(actor.get('id') or '')
        mentioner_keycloak_id: str | None = None
        lookup_failed = False
        if mentioner_idp_id:
            try:
                mentioner_keycloak_id = (
                    await self.token_manager.get_user_id_from_idp_user_id(
                        mentioner_idp_id, ProviderType.BITBUCKET_DATA_CENTER
                    )
                )
            except Exception:
                lookup_failed = True
                logger.warning(
                    '[Bitbucket DC] Keycloak lookup for mentioner failed',
                    extra={
                        'mentioner_slug': mentioner_slug,
                        'mentioner_idp_id': mentioner_idp_id,
                    },
                    exc_info=True,
                )

        # A transient Keycloak error leaves us unsure whether the mentioner is
        # enrolled. Drop the event rather than guess -- we must neither
        # silently run as the installer nor wrongly tell an enrolled user to
        # sign up.
        if lookup_failed:
            logger.info(
                '[Bitbucket DC] Dropping event: Keycloak lookup failed, '
                'enrollment status unknown',
                extra={'mentioner_slug': mentioner_slug},
            )
            return

        # Mirror the GitHub manager: a mentioner with no OHE account is NOT run
        # as the installer. Refuse the job and reply asking them to sign up, so
        # every job runs as -- and is billed to -- the actual requester, with
        # correct git attribution.
        if not mentioner_keycloak_id:
            logger.info(
                '[Bitbucket DC] Mentioner has no OHE account; asking them to sign '
                'up instead of starting a job',
                extra={
                    'mentioner_slug': mentioner_slug,
                    'mentioner_idp_id': mentioner_idp_id,
                },
            )
            await self._send_user_not_found_message(
                message, installer_user_id, mentioner_slug
            )
            return

        if mentioner_keycloak_id != installer_user_id:
            logger.info(
                '[Bitbucket DC] Running job as mentioner instead of installer',
                extra={
                    'mentioner_slug': mentioner_slug,
                    'mentioner_idp_id': mentioner_idp_id,
                    'mentioner_keycloak_id': mentioner_keycloak_id,
                    'installer_user_id': installer_user_id,
                },
            )

        # Acknowledge receipt with a 👀 reaction on the triggering comment,
        # mirroring the GitHub manager. Posted as the resolved invoking user.
        # Best-effort: failures (e.g. legacy BBDC without the reactions
        # endpoint) must not block conversation creation.
        await self._add_eyes_reaction(message, project_key, repo_slug)

        bitbucket_view = await BitbucketDCFactory.create_bitbucket_dc_view_from_payload(
            message,
            keycloak_user_id=mentioner_keycloak_id,
            installer_keycloak_user_id=installer_user_id,
        )
        logger.info(
            '[Bitbucket DC] Creating job',
            extra={
                'username': bitbucket_view.user_info.username,
                'full_repo_name': bitbucket_view.full_repo_name,
                'issue_number': bitbucket_view.issue_number,
            },
        )
        await self.start_job(bitbucket_view)

    def is_job_requested(self, message: Message) -> bool:
        self._confirm_incoming_source_type(message)
        return BitbucketDCFactory.is_pr_comment(
            message
        ) or BitbucketDCFactory.is_pr_comment(message, inline=True)

    async def send_message(
        self, message: str, bitbucket_view: ResolverViewInterface
    ) -> None:
        bitbucket_service = self._posting_service()

        if isinstance(bitbucket_view, BitbucketDCInlinePRComment):
            await bitbucket_service.reply_to_pr_comment(
                owner=bitbucket_view.project_key,
                repo_slug=bitbucket_view.repo_slug,
                pr_id=bitbucket_view.issue_number,
                body=message,
                parent_comment_id=bitbucket_view.parent_comment_id,
                anchor={
                    'path': bitbucket_view.file_location,
                    'line': bitbucket_view.line_number,
                    'lineType': bitbucket_view.line_type,
                    'fileType': bitbucket_view.file_type,
                },
            )
        elif isinstance(bitbucket_view, BitbucketDCPRComment):
            await bitbucket_service.reply_to_pr_comment(
                owner=bitbucket_view.project_key,
                repo_slug=bitbucket_view.repo_slug,
                pr_id=bitbucket_view.issue_number,
                body=message,
                parent_comment_id=bitbucket_view.parent_comment_id,
            )
        else:
            logger.warning(
                '[Bitbucket DC] Unsupported view type',
                extra={'view_type': type(bitbucket_view).__name__},
            )

    async def start_job(self, bitbucket_view: BitbucketDCViewType) -> None:
        try:
            user_info = bitbucket_view.user_info
            try:
                logger.info(
                    '[Bitbucket DC] Starting job',
                    extra={
                        'username': user_info.username,
                        'full_repo_name': bitbucket_view.full_repo_name,
                        'issue_number': bitbucket_view.issue_number,
                    },
                )

                user_token = await self.token_manager.get_idp_token_for_user(
                    user_info.keycloak_user_id, ProviderType.BITBUCKET_DATA_CENTER
                )
                if not user_token:
                    logger.warning(
                        '[Bitbucket DC] No Bitbucket DC token for installer',
                        extra={'keycloak_user_id': user_info.keycloak_user_id},
                    )
                    raise MissingSettingsError('Missing settings')

                secret_store = Secrets(
                    provider_tokens=MappingProxyType(
                        {
                            ProviderType.BITBUCKET_DATA_CENTER: ProviderToken(
                                token=SecretStr(user_token),
                                user_id=str(user_info.user_id),
                            )
                        }
                    )
                )

                conversation_id = await bitbucket_view.initialize_new_conversation()
                saas_user_auth = await get_saas_user_auth(
                    user_info.keycloak_user_id, self.token_manager
                )
                await bitbucket_view.create_new_conversation(
                    self.jinja_env,
                    secret_store.provider_tokens,
                    conversation_id,
                    saas_user_auth,
                )
                conversation_id_hex = bitbucket_view.conversation_id

                logger.info(
                    '[Bitbucket DC] Created conversation',
                    extra={
                        'conversation_id': conversation_id_hex,
                        'username': user_info.username,
                    },
                )
                conversation_link = CONVERSATION_URL.format(conversation_id_hex)
                org_note = await org_note_for_reply(
                    user_info.keycloak_user_id, bitbucket_view.resolved_org_id
                )
                msg_info = (
                    f"I'm on it! {user_info.username} can track my progress "
                    f'[here]({conversation_link}){org_note}'
                )

            except DailySandboxLimitReached:
                msg_info = get_usage_limit_message(user_info.username)

            except MissingSettingsError:
                logger.warning(
                    '[Bitbucket DC] Missing settings',
                    extra={'username': user_info.username},
                    exc_info=True,
                )
                msg_info = (
                    f'@{user_info.username} please re-login into '
                    f'[OpenHands Cloud]({HOST_URL}) before starting a job.'
                )

            except LLMAuthenticationError:
                logger.warning(
                    '[Bitbucket DC] LLM authentication error',
                    extra={'username': user_info.username},
                    exc_info=True,
                )
                msg_info = (
                    f'@{user_info.username} please set a valid LLM API key in '
                    f'[OpenHands Cloud]({HOST_URL}) before starting a job.'
                )

            except SessionExpiredError:
                logger.warning(
                    '[Bitbucket DC] Session expired',
                    extra={'username': user_info.username},
                    exc_info=True,
                )
                msg_info = get_session_expired_message(user_info.username)

            await self.send_message(msg_info, bitbucket_view)

        except Exception:
            logger.exception('[Bitbucket DC] Error starting job', stack_info=True)
            await self.send_message(
                'Uh oh! There was an unexpected error starting the job :(',
                bitbucket_view,
            )
