export const SECRET_NAME_PATTERN_SOURCE = "^[a-zA-Z][a-zA-Z0-9_]{0,63}$";
export const SECRET_NAME_PATTERN = new RegExp(SECRET_NAME_PATTERN_SOURCE);

/** Whether a user-typed secret name is one an agent environment accepts. */
export function isSecretNameValid(name: string): boolean {
  return SECRET_NAME_PATTERN.test(name);
}
