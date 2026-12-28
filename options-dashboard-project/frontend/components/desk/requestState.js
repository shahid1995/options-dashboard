import { isAuthError } from "@/lib/api";

export function loadPaperRecords(request, { setData, setLoading, setError, setSessionExpired }) {
  return request
    .then((data) => {
      setData(data);
    })
    .catch((error) => {
      if (isAuthError(error)) setSessionExpired(true);
      else setError(error.message);
    })
    .finally(() => {
      setLoading(false);
    });
}
