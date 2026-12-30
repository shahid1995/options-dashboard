// Shared session-verification helper used by paper views to avoid duplicating
// the same auth-status check logic across components.
import { getStatus, isAuthError } from "./api";

export function runSessionCheck({ setLoggedIn, setSessionExpired, setError }) {
  setError(null);
  setLoggedIn(null);
  getStatus()
    .then((s) => {
      setLoggedIn(!!s.logged_in);
      if (!s.logged_in) setSessionExpired(true);
    })
    .catch((e) => {
      if (isAuthError(e)) {
        setSessionExpired(true);
        setLoggedIn(false);
      } else {
        setError(e?.message || "Could not verify your session");
      }
    });
}
