/**
 * Query parameter `/login` receives after a person explicitly signs out.
 *
 * With OAuth v2 and a single login provider, `/login` normally forwards
 * straight to that provider. Right after an explicit sign-out the provider
 * usually still holds its own session, so that forward would sign the person
 * straight back in. This marker tells `/login` to show a signed-out
 * confirmation and wait for the person to choose to sign in again.
 */
export const SIGNED_OUT_PARAM = "signed_out";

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
