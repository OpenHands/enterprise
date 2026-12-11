import React from "react";
import { useTranslation } from "react-i18next";
import {
  IoAddCircleOutline,
  IoLogOutOutline,
  IoPersonAddOutline,
} from "react-icons/io5";
import { useLogout } from "#/hooks/mutation/use-logout";
import { useMe } from "#/hooks/query/use-me";
import { useConfig } from "#/hooks/query/use-config";
import { useOrgTypeAndAccess } from "#/hooks/use-org-type-and-access";
import { cn } from "#/utils/utils";
import { OrgSelector } from "../org/org-selector";
import { I18nKey } from "#/i18n/declaration";
import { SUPER_ADMIN_ENTRY_ITEM } from "#/constants/super-admin-nav";
import { canAccessSuperAdminDashboard } from "#/utils/org/super-admin-access";
import { useSettingsNavItems } from "#/hooks/use-settings-nav-items";
import DocumentIcon from "#/icons/document.svg?react";
import { ContextMenuListItem } from "../context-menu/context-menu-list-item";
import { ContextMenuContainer } from "../context-menu/context-menu-container";
import { ContextMenuCTA } from "../context-menu/context-menu-cta";
import { ContextMenuNavLink } from "../context-menu/context-menu-nav-link";
import { useShouldHideOrgSelector } from "#/hooks/use-should-hide-org-selector";
import { useBreakpoint } from "#/hooks/use-breakpoint";
import { SettingsNavHeader } from "../settings/settings-nav-header";
import { SettingsNavDivider } from "../settings/settings-nav-divider";
import { useAppMode } from "#/hooks/use-app-mode";

const contextMenuListItemClassName = cn(
  "flex items-center gap-2 p-2 h-auto hover:bg-white/10 hover:text-white rounded text-xs",
);

interface UserContextMenuProps {
  onClose: () => void;
  onOpenInviteModal: () => void;
  onOpenCreateOrganizationModal?: () => void;
  onOpenOrganizationPreviewModal?: () => void;
}

export function UserContextMenu({
  onClose,
  onOpenInviteModal,
  onOpenCreateOrganizationModal,
  onOpenOrganizationPreviewModal,
}: UserContextMenuProps) {
  const { t } = useTranslation();
  const { mutate: logout } = useLogout();
  const { data: me } = useMe();
  const { data: config } = useConfig();
  const { isPersonalOrg } = useOrgTypeAndAccess();
  const settingsNavItems = useSettingsNavItems();
  const shouldHideSelector = useShouldHideOrgSelector();
  const isMobile = useBreakpoint(768);
  const { isSaas, isEnterpriseCloud, isEnterpriseSelfHosted } = useAppMode();

  // Keep all nav items including headers and dividers for proper section grouping
  const navItems = settingsNavItems;

  // Super Admins hold create_organization; anyone else may create (and own)
  // an organization when self-service creation is on for the instance. The
  // server enforces the same rule.
  const canCreateOrganization =
    me?.permissions?.includes("create_organization") === true ||
    config?.feature_flags?.allow_self_service_org_creation === true;
  const showSuperAdmin = canAccessSuperAdminDashboard(
    config?.feature_flags,
    me?.permissions,
  );
  const shouldShowOrganizationPreview =
    isSaas && !isEnterpriseSelfHosted && !canCreateOrganization;
  const shouldShowCreateOrganizationButton =
    isSaas && (canCreateOrganization || shouldShowOrganizationPreview);

  const hasOrgHeader = navItems.some(
    (item) =>
      item.type === "header" &&
      item.text === I18nKey.SETTINGS$ORG_SETTINGS_HEADER,
  );

  const showInviteButton =
    me?.permissions?.includes("invite_user_to_organization") === true &&
    !isPersonalOrg;

  const isCTAEnabled = isEnterpriseCloud && !isMobile;

  const handleLogout = () => {
    logout();
    onClose();
  };

  const handleInviteMemberClick = () => {
    onOpenInviteModal();
    onClose();
  };

  const handleCreateOrganizationClick = () => {
    if (canCreateOrganization) {
      onOpenCreateOrganizationModal?.();
    } else if (shouldShowOrganizationPreview) {
      onOpenOrganizationPreviewModal?.();
    }
    onClose();
  };

  return (
    <ContextMenuContainer testId="user-context-menu" onClose={onClose}>
      <div className="flex flex-col gap-3 w-[248px]">
        <h3 className="text-lg font-semibold text-white">
          {t(I18nKey.ORG$ACCOUNT)}
        </h3>

        <div className="flex flex-col items-start gap-0">
          {!shouldHideSelector && (
            <div className="w-full relative mb-2">
              <OrgSelector />
            </div>
          )}

          <div className="flex flex-col items-start gap-0 w-full">
            {shouldShowCreateOrganizationButton && (
              <ContextMenuListItem
                onClick={handleCreateOrganizationClick}
                className={contextMenuListItemClassName}
              >
                <IoAddCircleOutline className="text-white" size={16} />
                {t(I18nKey.ORG$CREATE_ORGANIZATION)}
              </ContextMenuListItem>
            )}

            {showSuperAdmin && (
              <ContextMenuNavLink
                item={SUPER_ADMIN_ENTRY_ITEM}
                onClick={onClose}
              />
            )}

            {/* Show Invite button at top if no ORG SETTINGS header exists */}
            {showInviteButton && !hasOrgHeader && (
              <ContextMenuListItem
                onClick={handleInviteMemberClick}
                className={contextMenuListItemClassName}
              >
                <IoPersonAddOutline className="text-white" size={16} />
                {t(I18nKey.ORG$INVITE_ORG_MEMBERS)}
              </ContextMenuListItem>
            )}

            {navItems.map((renderedItem, index) => {
              if (renderedItem.type === "header") {
                const isOrgHeader =
                  renderedItem.text === I18nKey.SETTINGS$ORG_SETTINGS_HEADER;
                return (
                  <React.Fragment key={`header-${renderedItem.text}`}>
                    <SettingsNavHeader
                      text={renderedItem.text}
                      className="px-2 pt-2 pb-1"
                    />
                    {/* Add Invite Organization Members right after ORG SETTINGS header */}
                    {isOrgHeader && showInviteButton && (
                      <ContextMenuListItem
                        onClick={handleInviteMemberClick}
                        className={contextMenuListItemClassName}
                      >
                        <IoPersonAddOutline className="text-white" size={16} />
                        {t(I18nKey.ORG$INVITE_ORG_MEMBERS)}
                      </ContextMenuListItem>
                    )}
                  </React.Fragment>
                );
              }

              if (renderedItem.type === "divider") {
                return (
                  <SettingsNavDivider
                    key={`divider-${index}`}
                    className="my-1.5"
                  />
                );
              }

              return (
                <ContextMenuNavLink
                  key={renderedItem.item.to}
                  item={renderedItem.item}
                  onClick={onClose}
                  disabled={renderedItem.disabled}
                  disabledAgentName={renderedItem.disabledAgentName}
                />
              );
            })}
          </div>

          <SettingsNavDivider className="my-1.5" />

          <a
            href="https://docs.openhands.dev"
            target="_blank"
            rel="noopener noreferrer"
            onClick={onClose}
            className="flex items-center gap-2 p-2 cursor-pointer hover:bg-white/10 hover:text-white rounded w-full text-xs"
          >
            <DocumentIcon className="text-white" width={16} height={16} />
            {t(I18nKey.SIDEBAR$DOCS)}
          </a>

          {/* Only show logout in saas mode - oss mode has no session to invalidate */}
          {isSaas && (
            <ContextMenuListItem
              onClick={handleLogout}
              className={contextMenuListItemClassName}
            >
              <IoLogOutOutline className="text-white" size={16} />
              {t(I18nKey.ACCOUNT_SETTINGS$LOGOUT)}
            </ContextMenuListItem>
          )}
        </div>
      </div>

      {isCTAEnabled && <ContextMenuCTA />}
    </ContextMenuContainer>
  );
}
