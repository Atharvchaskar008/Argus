// Client-side filtering for folder uploads.
//
// A browser directory picker hands back every file under the chosen folder.
// On a real project that includes node_modules, .git and build output, which
// can be tens of thousands of files and hundreds of megabytes. Filtering here
// means the user never waits on an upload the server would reject anyway.
// The server applies the same rules again; this is convenience, not security.

export const MAX_FILES = 5000;
export const MAX_TOTAL_BYTES = 60 * 1024 * 1024; // 60 MB
export const MAX_FILE_BYTES = 4 * 1024 * 1024; // 4 MB

const SKIP_DIRS = new Set([
  '.git', '.hg', '.svn', '__pycache__', 'node_modules', '.venv', 'venv',
  'env', 'dist', 'build', '.next', '.nuxt', 'out', 'target', 'vendor',
  'coverage', '.pytest_cache', '.mypy_cache', '.ruff_cache', '.tox',
  'site-packages', '.gradle', '.idea', '.vscode', 'bower_components',
  '.terraform', 'Pods', '.dart_tool', '.cache', '.parcel-cache',
]);

const SKIP_EXTENSIONS = new Set([
  'png', 'jpg', 'jpeg', 'gif', 'bmp', 'ico', 'webp', 'svg', 'avif',
  'mp3', 'mp4', 'mov', 'avi', 'mkv', 'wav', 'flac', 'ogg', 'webm',
  'zip', 'tar', 'gz', 'bz2', 'xz', '7z', 'rar', 'jar', 'war',
  'exe', 'dll', 'so', 'dylib', 'bin', 'dat', 'db', 'sqlite',
  'pdf', 'doc', 'docx', 'xls', 'xlsx', 'ppt', 'pptx',
  'woff', 'woff2', 'ttf', 'otf', 'eot',
  'pyc', 'pyo', 'class', 'o', 'a', 'obj', 'pdb', 'lock', 'pack', 'idx',
]);

export const relativePathOf = (file) =>
  file.webkitRelativePath || file.relativePath || file.name || '';

const extensionOf = (name) => {
  const dot = name.lastIndexOf('.');
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : '';
};

/**
 * Split a FileList into what is worth uploading and what is not.
 * Returns { accepted, skipped, bytes, truncated, rootName }.
 */
export function selectUploadableFiles(fileList) {
  const all = Array.from(fileList || []);
  const accepted = [];
  let skipped = 0;
  let bytes = 0;
  let truncated = false;

  for (const file of all) {
    const path = relativePathOf(file);
    if (!path) {
      skipped += 1;
      continue;
    }

    const segments = path.split('/').filter(Boolean);
    const inSkippedDir = segments.slice(0, -1).some((part) => SKIP_DIRS.has(part));
    if (inSkippedDir || SKIP_EXTENSIONS.has(extensionOf(path)) || file.size > MAX_FILE_BYTES) {
      skipped += 1;
      continue;
    }

    if (accepted.length >= MAX_FILES || bytes + file.size > MAX_TOTAL_BYTES) {
      truncated = true;
      skipped += 1;
      continue;
    }

    accepted.push(file);
    bytes += file.size;
  }

  const firstPath = accepted.length ? relativePathOf(accepted[0]) : '';
  const rootName = firstPath.includes('/') ? firstPath.split('/')[0] : '';

  return { accepted, skipped, bytes, truncated, rootName, total: all.length };
}

/** Build the multipart body the /analyze/upload endpoint expects. */
export function buildUploadForm(files, name) {
  const form = new FormData();
  for (const file of files) {
    form.append('files', file, file.name);
    form.append('paths', relativePathOf(file));
  }
  if (name) form.append('name', name);
  return form;
}

export function buildArchiveForm(file, name) {
  const form = new FormData();
  form.append('archive', file, file.name);
  if (name) form.append('name', name);
  return form;
}

export function formatBytes(bytes) {
  if (!bytes) return '0 B';
  const units = ['B', 'KB', 'MB', 'GB'];
  const index = Math.min(Math.floor(Math.log(bytes) / Math.log(1024)), units.length - 1);
  const value = bytes / 1024 ** index;
  return `${value >= 10 || index === 0 ? Math.round(value) : value.toFixed(1)} ${units[index]}`;
}

/**
 * Walk a DataTransfer tree from a drag-and-drop of a folder.
 * Returns files tagged with a relativePath, mirroring the picker's shape.
 */
export async function filesFromDataTransfer(dataTransfer) {
  const items = Array.from(dataTransfer.items || []);
  const entries = items
    .map((item) => (item.webkitGetAsEntry ? item.webkitGetAsEntry() : null))
    .filter(Boolean);

  if (!entries.length) return Array.from(dataTransfer.files || []);

  const collected = [];

  const readEntry = (entry, prefix) =>
    new Promise((resolve) => {
      if (entry.isFile) {
        entry.file(
          (file) => {
            file.relativePath = prefix ? `${prefix}/${entry.name}` : entry.name;
            collected.push(file);
            resolve();
          },
          () => resolve(),
        );
        return;
      }
      if (!entry.isDirectory) return resolve();
      if (SKIP_DIRS.has(entry.name)) return resolve();

      const reader = entry.createReader();
      const nextPrefix = prefix ? `${prefix}/${entry.name}` : entry.name;
      const batches = [];

      const readBatch = () => {
        reader.readEntries(
          (results) => {
            if (!results.length) {
              Promise.all(batches).then(resolve);
              return;
            }
            for (const child of results) batches.push(readEntry(child, nextPrefix));
            readBatch();
          },
          () => resolve(),
        );
      };
      readBatch();
    });

  await Promise.all(entries.map((entry) => readEntry(entry, '')));
  return collected;
}
