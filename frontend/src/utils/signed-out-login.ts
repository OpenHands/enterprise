/**
 * Query parameter `/login` receives after a person explicitly signs out.
 *
 * With OAuth v2 and a single login provider, `/login` normally forwards
 * straight to that provider. Right after an explicit sign-out the provider
 * usually still holds its own session, so that forward would sign the person
 * straight back in. This marker tells `/login` to show a signed-out
 * confirmation and wait for the person to choose to sign in again.
 */
const SIGNED_OUT_PARAM = "signed_out";
const SIGNED_OUT_STORAGE_KEY = "openhands_signed_out";

/** Share the sign-out state across tabs until the user chooses a provider. */
export function setSignedOutLogin(signedOut: boolean): void {
  try {
    if (signedOut) {
      localStorage.setItem(SIGNED_OUT_STORAGE_KEY, "1");
    } else {
      localStorage.removeItem(SIGNED_OUT_STORAGE_KEY);
    }
  } catch {
    // The logout URL still carries the marker if storage is unavailable.
  }
}

export function hasSignedOutLogin(): boolean {
  try {
    return localStorage.getItem(SIGNED_OUT_STORAGE_KEY) === "1";
  } catch {
    return false;
  }
}

export function subscribeSignedOutLogin(onChange: () => void): () => void {
  const handleStorage = (event: StorageEvent) => {
    if (event.key === SIGNED_OUT_STORAGE_KEY || event.key === null) onChange();
  };
  window.addEventListener("storage", handleStorage);
  return () => window.removeEventListener("storage", handleStorage);
}

/** Whether `/login` was reached through an explicit sign-out. */
export function isSignedOutLogin(searchParams: URLSearchParams): boolean {
  return searchParams.get(SIGNED_OUT_PARAM) === "1";
}

/**
 * The `/login` URL to land on after an explicit sign-out. The page the person
 * signed out from becomes `returnTo` (as the root layout's sign-in redirect
 * would have done), so signing in again returns them there.
 */
export function buildSignedOutLoginUrl(currentPath: string): string {
  const params = new URLSearchParams({ [SIGNED_OUT_PARAM]: "1" });
  if (currentPath && currentPath !== "/") {
    params.set("returnTo", currentPath);
  }
  return `/login?${params.toString()}`;
}
