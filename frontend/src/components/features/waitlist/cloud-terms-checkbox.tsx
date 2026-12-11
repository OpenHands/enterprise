import React from "react";
import { Trans } from "react-i18next";
import { I18nKey } from "#/i18n/declaration";
import {
  FREE_CREDITS_PROMOTION_TERMS_URL,
  PRIVACY_POLICY_URL,
  TERMS_OF_SERVICE_URL,
} from "#/constants/legal-links";

const linkClassName =
  "underline underline-offset-2 text-blue-500 hover:text-blue-700";

function LegalLink({
  href,
  children,
}: {
  href: string;
  children?: React.ReactNode;
}) {
  return (
    <a
      href={href}
      target="_blank"
      rel="noopener noreferrer"
      className={linkClassName}
    >
      {children}
    </a>
  );
}

export function CloudTermsCheckbox({ onChange }: { onChange: () => void }) {
  return (
    <label className="flex items-start gap-2">
      <input type="checkbox" className="mt-1" onChange={onChange} />
      <span>
        <Trans
          i18nKey={I18nKey.TOS$ACCEPT_CLOUD_TERMS}
          components={{
            tos: <LegalLink href={TERMS_OF_SERVICE_URL} />,
            promotion: <LegalLink href={FREE_CREDITS_PROMOTION_TERMS_URL} />,
            privacy: <LegalLink href={PRIVACY_POLICY_URL} />,
          }}
        />
      </span>
    </label>
  );
}
