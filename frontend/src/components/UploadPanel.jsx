import { useCallback, useRef, useState } from 'react';
import { FolderUp, FileArchive, X } from 'lucide-react';
import { useRepo } from '../context/RepoContext';
import {
  MAX_FILES,
  filesFromDataTransfer,
  formatBytes,
  selectUploadableFiles,
} from '../lib/upload';

const ACCENT = '#000000';
const MUTED = '#666666';
const BORDER = '#E5E5E5';

export default function UploadPanel() {
  const { startUpload, isAnalyzing } = useRepo();
  const [selection, setSelection] = useState(null);
  const [archive, setArchive] = useState(null);
  const [dragging, setDragging] = useState(false);
  const [problem, setProblem] = useState(null);

  const folderInput = useRef(null);
  const zipInput = useRef(null);

  const clear = () => {
    setSelection(null);
    setArchive(null);
    setProblem(null);
    if (folderInput.current) folderInput.current.value = '';
    if (zipInput.current) zipInput.current.value = '';
  };

  const takeFiles = useCallback((fileList) => {
    setArchive(null);
    setProblem(null);
    const result = selectUploadableFiles(fileList);
    if (!result.accepted.length) {
      setSelection(null);
      setProblem(
        result.total
          ? 'None of those files can be analysed. Source files only — build output, dependencies and binaries are skipped.'
          : 'That folder looks empty.',
      );
      return;
    }
    setSelection(result);
  }, []);

  const takeArchive = useCallback((file) => {
    setSelection(null);
    setProblem(null);
    if (!file.name.toLowerCase().endsWith('.zip')) {
      setArchive(null);
      setProblem('Only .zip archives are supported.');
      return;
    }
    setArchive(file);
  }, []);

  const onDrop = useCallback(async (event) => {
    event.preventDefault();
    setDragging(false);
    const dropped = Array.from(event.dataTransfer.files || []);
    if (dropped.length === 1 && dropped[0].name.toLowerCase().endsWith('.zip')) {
      takeArchive(dropped[0]);
      return;
    }
    takeFiles(await filesFromDataTransfer(event.dataTransfer));
  }, [takeArchive, takeFiles]);

  const submit = () => {
    if (archive) {
      startUpload({ archive, name: archive.name.replace(/\.zip$/i, '') });
    } else if (selection) {
      startUpload({
        files: selection.accepted,
        name: selection.rootName || 'Uploaded folder',
      });
    }
  };

  const ready = Boolean(archive || selection);

  return (
    <div style={{ textAlign: 'left' }}>
      <div
        onDragOver={(e) => { e.preventDefault(); setDragging(true); }}
        onDragLeave={() => setDragging(false)}
        onDrop={onDrop}
        style={{
          border: `1px ${dragging ? 'solid' : 'dashed'} ${dragging ? ACCENT : '#A0A0A0'}`,
          backgroundColor: dragging ? '#F5F5F5' : '#FAFAFA',
          borderRadius: '6px',
          padding: '2.25rem 1.5rem',
          textAlign: 'center',
          transition: 'all 0.15s',
        }}
      >
        <FolderUp size={26} color={ACCENT} />
        <p style={{ fontSize: '16px', fontWeight: 600, margin: '0.75rem 0 0.25rem' }}>
          Drop a project folder or a .zip here
        </p>
        <p style={{ fontSize: '13px', color: MUTED, marginBottom: '1.25rem' }}>
          Analysed on the server and deleted afterwards. Nothing is sent to GitHub,
          so this works for private code without signing in.
        </p>

        <div style={{ display: 'flex', gap: '0.75rem', justifyContent: 'center', flexWrap: 'wrap' }}>
          <button
            type="button"
            onClick={() => folderInput.current?.click()}
            disabled={isAnalyzing}
            style={buttonStyle(true, isAnalyzing)}
          >
            <FolderUp size={15} /> Choose folder
          </button>
          <button
            type="button"
            onClick={() => zipInput.current?.click()}
            disabled={isAnalyzing}
            style={buttonStyle(false, isAnalyzing)}
          >
            <FileArchive size={15} /> Choose .zip
          </button>
        </div>

        <input
          ref={folderInput}
          type="file"
          webkitdirectory=""
          directory=""
          multiple
          hidden
          onChange={(e) => takeFiles(e.target.files)}
        />
        <input
          ref={zipInput}
          type="file"
          accept=".zip,application/zip"
          hidden
          onChange={(e) => e.target.files?.[0] && takeArchive(e.target.files[0])}
        />
      </div>

      {problem && (
        <p style={{ marginTop: '1rem', fontSize: '13px', color: '#B00020' }}>{problem}</p>
      )}

      {ready && (
        <div
          style={{
            marginTop: '1rem',
            border: `1px solid ${BORDER}`,
            borderRadius: '6px',
            padding: '1rem 1.15rem',
            backgroundColor: '#FFFFFF',
          }}
        >
          <div style={{ display: 'flex', alignItems: 'flex-start', justifyContent: 'space-between', gap: '1rem' }}>
            <div>
              <div className="font-mono" style={{ fontSize: '14px', fontWeight: 600 }}>
                {archive ? archive.name : selection.rootName || 'Selected folder'}
              </div>
              <div style={{ fontSize: '13px', color: MUTED, marginTop: '0.3rem' }}>
                {archive ? (
                  <>Archive · {formatBytes(archive.size)}</>
                ) : (
                  <>
                    {selection.accepted.length} file{selection.accepted.length === 1 ? '' : 's'} ·{' '}
                    {formatBytes(selection.bytes)}
                    {selection.skipped > 0 && (
                      <> · {selection.skipped} skipped (dependencies, build output, binaries)</>
                    )}
                  </>
                )}
              </div>
              {selection?.truncated && (
                <div style={{ fontSize: '12px', color: '#8A6D00', marginTop: '0.35rem' }}>
                  Trimmed to the first {MAX_FILES} files to stay within the upload limit.
                </div>
              )}
            </div>
            <button
              type="button"
              onClick={clear}
              aria-label="Clear selection"
              style={{
                background: 'none', border: 'none', cursor: 'pointer',
                color: MUTED, padding: '0.2rem', lineHeight: 1,
              }}
            >
              <X size={16} />
            </button>
          </div>

          <button
            type="button"
            onClick={submit}
            disabled={isAnalyzing}
            style={{
              marginTop: '1rem',
              width: '100%',
              padding: '0.85rem 1rem',
              fontSize: '15px',
              fontWeight: 600,
              backgroundColor: isAnalyzing ? '#F5F5F5' : ACCENT,
              color: isAnalyzing ? '#A0A0A0' : '#FFFFFF',
              border: `1px solid ${isAnalyzing ? BORDER : ACCENT}`,
              borderRadius: '4px',
              cursor: isAnalyzing ? 'not-allowed' : 'pointer',
            }}
          >
            {isAnalyzing ? 'Analyzing…' : 'Analyze this project'}
          </button>
        </div>
      )}
    </div>
  );
}

function buttonStyle(primary, disabled) {
  return {
    display: 'inline-flex',
    alignItems: 'center',
    gap: '0.45rem',
    padding: '0.6rem 1.1rem',
    fontSize: '14px',
    fontWeight: 600,
    border: `1px solid ${disabled ? BORDER : ACCENT}`,
    backgroundColor: primary && !disabled ? ACCENT : '#FFFFFF',
    color: primary && !disabled ? '#FFFFFF' : disabled ? '#A0A0A0' : ACCENT,
    borderRadius: '4px',
    cursor: disabled ? 'not-allowed' : 'pointer',
  };
}
