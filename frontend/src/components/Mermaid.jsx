import { useEffect, useMemo, useRef, useState } from 'react';

let _idCounter = 0;
let _mermaidPromise = null;

/**
 * Load and configure Mermaid on first use.
 *
 * Mermaid (with KaTeX) is one of the largest dependencies in the bundle, and
 * the landing page never draws a diagram, so it is imported dynamically to
 * keep it out of the initial download.
 */
function loadMermaid() {
  if (!_mermaidPromise) {
    _mermaidPromise = import('mermaid').then(({ default: mermaid }) => {
      mermaid.initialize({
        startOnLoad: false, // we render manually, so never scan the document
        theme: 'default',
        securityLevel: 'strict',
        fontFamily: 'IBM Plex Sans, system-ui, sans-serif',
        flowchart: { htmlLabels: true, curve: 'basis', useMaxWidth: true },
      });
      return mermaid;
    });
  }
  return _mermaidPromise;
}

/** Strip the wrappers an LLM tends to add around diagram source. */
function cleanChart(chart) {
  if (!chart) return '';
  return chart
    .replace(/\\n/g, '\n')
    .replace(/\\t/g, '  ')
    .replace(/^```[a-z]*\n?/i, '')
    .replace(/\n?```$/i, '')
    .trim();
}

export default function Mermaid({ chart }) {
  const containerRef = useRef(null);
  const [idSuffix] = useState(() => ++_idCounter);
  // Keyed by the diagram it belongs to, so a new chart clears a stale failure
  // without the effect having to call setState in its body.
  const [failure, setFailure] = useState(null);

  const cleaned = useMemo(() => cleanChart(chart), [chart]);
  const problem = cleaned.length < 5 ? 'No diagram data available.' : null;
  const message = problem || (failure?.key === cleaned ? failure.message : null);

  useEffect(() => {
    if (!cleaned || cleaned.length < 5) return;
    let cancelled = false;

    (async () => {
      try {
        const mermaid = await loadMermaid();
        const { svg } = await mermaid.render(`mermaid-chart-${idSuffix}`, cleaned);
        if (cancelled) return;
        // The node is always mounted, so a previous failure cannot block this.
        if (containerRef.current) containerRef.current.innerHTML = svg;
      } catch (err) {
        if (cancelled) return;
        console.error('Mermaid render failed:', err);
        setFailure({
          key: cleaned,
          message: err?.message || 'Invalid Mermaid syntax',
        });
      }
    })();

    return () => { cancelled = true; };
  }, [cleaned, idSuffix]);

  return (
    <>
      {message && (
        <div
          role="status"
          style={{
            padding: '1rem 1.15rem',
            border: '1px solid #E5E5E5',
            backgroundColor: '#FAFAFA',
            borderRadius: '4px',
            color: '#666666',
            fontSize: '14px',
          }}
        >
          <strong style={{ color: '#000000' }}>Diagram unavailable</strong>
          <div style={{ marginTop: '0.35rem', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}>
            {message}
          </div>
          {chart && (
            <details style={{ marginTop: '0.75rem' }}>
              <summary style={{ cursor: 'pointer', fontSize: '13px' }}>Show diagram source</summary>
              <pre className="font-mono" style={{ fontSize: '12px', overflowX: 'auto', marginTop: '0.5rem' }}>
                {chart}
              </pre>
            </details>
          )}
        </div>
      )}
      <div
        ref={containerRef}
        aria-hidden={Boolean(message)}
        style={{
          display: message ? 'none' : 'flex',
          justifyContent: 'center',
          width: '100%',
          overflowX: 'auto',
          padding: '1rem',
          minHeight: message ? 0 : '120px',
        }}
      />
    </>
  );
}
