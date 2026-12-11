/* eslint-disable react-refresh/only-export-components --
   The provider and its hook belong together; splitting them across files to
   satisfy a dev-only fast-refresh hint costs more than it returns. */
import { createContext, useContext, useState, useRef, useCallback } from 'react';
import { apiUrl } from '../lib/api';
import { buildArchiveForm, buildUploadForm } from '../lib/upload';

const RepoContext = createContext();

export const RepoProvider = ({ children }) => {
  const [session, setSession] = useState(null);
  const [sessionState, setSessionState] = useState(null);
  const [logs, setLogs] = useState([]);
  const [isAnalyzing, setIsAnalyzing] = useState(false);
  const [error, setError] = useState(null);
  const eventSourceRef = useRef(null);

  const closeStream = useCallback(() => {
    if (eventSourceRef.current) {
      eventSourceRef.current.close();
      eventSourceRef.current = null;
    }
  }, []);

  const connectStream = useCallback((sessionId) => {
    closeStream();
    // withCredentials matters: sessions are scoped to their creator via the
    // session cookie, and EventSource omits cookies cross-origin without it
    // (which is exactly the dev setup, Vite on 5173 against Flask on 8000).
    const es = new EventSource(apiUrl(`/stream/${sessionId}`), { withCredentials: true });
    eventSourceRef.current = es;

    es.onmessage = (event) => {
      let payload;
      try {
        payload = JSON.parse(event.data);
      } catch {
        return; // keep-alive comment
      }

      if (payload.type === 'state') {
        setSessionState(payload.data);
      } else if (payload.type === 'log') {
        setLogs((prev) => [...prev, payload.data]);
      } else if (payload.type === 'done') {
        setIsAnalyzing(false);
        closeStream();
      } else if (payload.type === 'error') {
        setIsAnalyzing(false);
        setError(payload.data?.message || 'Analysis stream failed');
        setLogs((prev) => [...prev, { level: 'error', message: payload.data?.message }]);
        closeStream();
      }
    };

    es.onerror = () => {
      closeStream();
      setIsAnalyzing(false);
    };
  }, [closeStream]);

  const beginSession = useCallback((sessionId, label) => {
    setSession({ id: sessionId, repoUrl: label, label });
    connectStream(sessionId);
  }, [connectStream]);

  const reset = useCallback(() => {
    closeStream();
    setLogs([]);
    setError(null);
    setSession(null);
    setSessionState(null);
  }, [closeStream]);

  const failWith = useCallback((message) => {
    setIsAnalyzing(false);
    setError(message);
    setLogs([{ level: 'error', message, agent: 'System' }]);
  }, []);

  const startAnalysis = useCallback(async (repoUrl) => {
    reset();
    setIsAnalyzing(true);

    try {
      // Private-repo access is authorised by the session cookie. The GitHub
      // token is deliberately not held in JavaScript or localStorage, where
      // any XSS could read it.
      const res = await fetch(apiUrl('/analyze'), {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'include',
        body: JSON.stringify({ repo_url: repoUrl }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `Could not start analysis (${res.status})`);
      beginSession(data.session_id, repoUrl);
    } catch (err) {
      failWith(err.message);
    }
  }, [reset, beginSession, failWith]);

  /**
   * Analyse a local folder or a .zip archive. Nothing is sent to GitHub, so
   * this works for private code without signing in.
   */
  const startUpload = useCallback(async ({ files, archive, name }) => {
    reset();
    setIsAnalyzing(true);

    try {
      const body = archive
        ? buildArchiveForm(archive, name)
        : buildUploadForm(files || [], name);

      const res = await fetch(apiUrl('/analyze/upload'), {
        method: 'POST',
        credentials: 'include',
        body, // no Content-Type: the browser sets the multipart boundary
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `Could not read that upload (${res.status})`);
      beginSession(data.session_id, data.name || name || 'Uploaded folder');
    } catch (err) {
      failWith(err.message);
    }
  }, [reset, beginSession, failWith]);

  const resetSession = useCallback(() => {
    reset();
    setIsAnalyzing(false);
  }, [reset]);

  return (
    <RepoContext.Provider
      value={{
        session,
        sessionState,
        logs,
        isAnalyzing,
        error,
        startAnalysis,
        startUpload,
        resetSession,
      }}
    >
      {children}
    </RepoContext.Provider>
  );
};

export const useRepo = () => useContext(RepoContext);
