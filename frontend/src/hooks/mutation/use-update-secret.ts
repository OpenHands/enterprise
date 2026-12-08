import { useMutation } from "@tanstack/react-query";
import { SecretsService } from "#/api/secrets-service";
import { organizationService } from "#/api/organization-service/organization-service.api";
import { SecretDeliverySettings } from "#/api/secrets-service.types";

export const useUpdateSecret = () =>
  useMutation({
    mutationFn: async ({
      secretToEdit,
      name,
      value,
      description,
      delivery,
      isShared,
      organizationId,
    }: {
      secretToEdit: string;
      name: string;
      /** New value. Omit to keep the stored one. */
      value?: string;
      description?: string;
      /** Omit to keep the stored delivery. */
      delivery?: SecretDeliverySettings;
      /** When true (and organizationId is set), update the org-shared
       * secret via the org-secrets endpoint. */
      isShared?: boolean;
      organizationId?: string | null;
    }) => {
      // Neither update endpoint changes the value, so a new one is written
      // separately. It goes second: a rejected rename then leaves the stored
      // value untouched. The server adds an approved host only in a write
      // that has the value, so the delivery goes with the value when there is
      // one.
      if (isShared && organizationId) {
        const updated = await organizationService.updateOrgSecret(
          organizationId,
          secretToEdit,
          { name, description },
        );
        const proxyHosts =
          delivery?.delivery === "proxy" ? delivery.proxy_hosts : undefined;
        if (delivery && !(value && proxyHosts)) {
          await organizationService.updateOrgSecretDelivery(
            organizationId,
            name,
            delivery,
          );
        }
        if (value) {
          await organizationService.replaceOrgSecretValue(
            organizationId,
            name,
            value,
            proxyHosts,
          );
        }
        return updated;
      }
      const updated = await (delivery && !value
        ? SecretsService.updateSecret(secretToEdit, name, description, delivery)
        : SecretsService.updateSecret(secretToEdit, name, description));
      if (value) {
        // Creating a secret under an existing name overwrites its value.
        await (delivery
          ? SecretsService.createSecret(name, value, description, delivery)
          : SecretsService.createSecret(name, value, description));
      }
      return updated;
    },
  });
