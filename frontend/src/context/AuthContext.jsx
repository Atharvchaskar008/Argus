/* eslint-disable react-refresh/only-export-components --
   The provider and its hook belong together; splitting them across files to
   satisfy a dev-only fast-refresh hint costs more than it returns. */
import { createContext, useContext, useState, useEffect, useCallback } from 'react';
import { API_BASE } from '../lib/api';

const AuthContext = createContext();

/**
 * Read the OAuth redirect payload once, at module load, so no effect has to
 * call setState on mount. The backend no longer puts the access token in this
 * URL -- it lives in the httpOnly session cookie -- so only the outcome flags
 * are read here.
 */
const redirect = (() => {
  if (typeof window === 'undefined') return { error: null, success: false };
  const params = new URLSearchParams(window.location.search);
  return {
    error: params.get('auth_error'),
    success: params.get('auth') === 'success',
  };
})();

/** Fetch the signed-in user. Pure: returns data, never touches state. */
async function requestUser() {
  const res = await fetch(`${API_BASE}/auth/user`, {
    headers: { 'Content-Type': 'application/json' },
    credentials: 'include',
  });
  if (!res.ok) return null;
  const data = await res.json();
  return data.authenticated && data.user ? data.user : null;
}

export const AuthProvider = ({ children }) => {
  const [user, setUser] = useState(null);
  const [isLoading, setIsLoading] = useState(true);
  const [repos, setRepos] = useState([]);
  const [isLoadingRepos, setIsLoadingRepos] = useState(false);
  const [authError, setAuthError] = useState(redirect.error);

  // Tidy the OAuth query string away. No state is set here.
  useEffect(() => {
    if (redirect.error || redirect.success) {
      window.history.replaceState({}, document.title, window.location.pathname);
    }
  }, []);

  // Resolve the session on mount. State is set after the await, not during the
  // effect body, so this does not trigger a cascading render.
  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const current = await requestUser();
        if (!cancelled) setUser(current);
      } catch (err) {
        console.error('Could not resolve the GitHub session:', err);
        if (!cancelled) setUser(null);
      } finally {
        if (!cancelled) setIsLoading(false);
      }
    })();
    return () => { cancelled = true; };
  }, []);

  /** Re-check the session on demand (event handler, not an effect). */
  const refreshAuth = useCallback(async () => {
    setIsLoading(true);
    try {
      setUser(await requestUser());
    } catch {
      setUser(null);
    } finally {
      setIsLoading(false);
    }
  }, []);

  const fetchRepos = useCallback(async () => {
    setIsLoadingRepos(true);
    try {
      // Authorised by the session cookie; the token is never held in JS.
      const res = await fetch(`${API_BASE}/auth/repos?per_page=100`, {
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
      });
      if (!res.ok) return [];
      const data = await res.json();
      const list = data.repos || [];
      setRepos(list);
      return list;
    } catch (err) {
      console.error('Could not fetch repositories:', err);
      return [];
    } finally {
      setIsLoadingRepos(false);
    }
  }, []);

  const login = useCallback(() => {
    window.location.href = `${API_BASE}/auth/github/login`;
  }, []);

  const logout = useCallback(async () => {
    try {
      await fetch(`${API_BASE}/auth/logout`, { method: 'POST', credentials: 'include' });
    } catch (err) {
      console.error('Logout failed:', err);
    }
    setUser(null);
    setRepos([]);
  }, []);

  const clearAuthError = useCallback(() => setAuthError(null), []);

  return (
    <AuthContext.Provider
      value={{
        user,
        isAuthenticated: Boolean(user),
        isLoading,
        repos,
        isLoadingRepos,
        authError,
        clearAuthError,
        login,
        logout,
        fetchRepos,
        refreshAuth,
      }}
    >
      {children}
    </AuthContext.Provider>
  );
};

export const useAuth = () => useContext(AuthContext);
