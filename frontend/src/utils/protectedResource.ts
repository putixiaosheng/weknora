import { buildProtectedFileRequest, resolveProtectedFileAccess } from './protectedFileAccess.ts';

export interface LoadedProtectedFile {
  blob: Blob;
  blobURL: string;
  fileName: string;
}

export const RESOURCE_PREVIEW_EVENT = 'weknora:resource-preview';

export const DOCUMENT_ATTACHMENT_REF = /^resource:\/\/[A-Za-z0-9_-]{22}$/;

export async function loadDocumentAttachment(
  source: string, kbId: string, signal: AbortSignal,
): Promise<Omit<LoadedProtectedFile, 'blobURL'>> {
  if (!kbId.trim() || !DOCUMENT_ATTACHMENT_REF.test(source)) {
    throw new Error('Invalid document attachment');
  }
  const access = resolveProtectedFileAccess({ mode: 'knowledgeBase', kbId });
  const request = buildProtectedFileRequest(source, access);
  if (!request) throw new Error('Document attachment access unavailable');
  const response = await fetch(request.url, { headers: request.headers, signal });
  if (!response.ok) throw new Error('Document attachment request failed: ' + response.status);
  const blob = await response.blob();
  const mime = response.headers.get('X-WeKnora-Preview-Mime');
  return {
    blob: mime && mime !== 'application/octet-stream' ? blob.slice(0, blob.size, mime) : blob,
    fileName: responseFileName(response.headers.get('Content-Disposition'), source),
  };
}

export function responseFileName(disposition: string | null, source: string): string {
  const encoded = disposition?.match(/(?:^|;)\s*filename\*\s*=\s*UTF-8'[^']*'([^;]+)/i)?.[1]?.trim();
  const plain = disposition?.match(/(?:^|;)\s*filename\s*=\s*(?:"((?:\\.|[^"\\])*)"|([^;]+))/i);
  let name = plain?.[1]?.replace(/\\(["\\])/g, '$1') ?? plain?.[2];
  if (encoded) {
    try { name = decodeURIComponent(encoded); } catch { /* use plain filename */ }
  }
  return (name || source.split('/').pop() || 'download').split(/[\\/]/).pop()!
    .replace(/[\x00-\x1f\x7f]/g, '').trim() || 'download';
}

// The browser cannot render an Office document as an <img>. Keep a real
// download link as fallback; the app's preview host intercepts normal clicks.
export function applyProtectedFile(img: HTMLImageElement, file: LoadedProtectedFile, source: string): void {
  const link = img.ownerDocument.createElement('a');
  link.href = file.blobURL;
  link.download = file.fileName;
  link.className = 'protected-resource-card';
  link.textContent = img.alt || file.fileName;
  link.title = file.fileName;
  link.dataset.protectedResource = source;
  img.replaceWith(link);
}
