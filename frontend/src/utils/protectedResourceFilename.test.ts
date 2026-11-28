import assert from 'node:assert/strict'
import test from 'node:test'

import { loadDocumentAttachment, responseFileName } from './protectedResource.ts'

for (const language of ['en', 'zh-CN', '']) {
  test(`extended UTF-8 download filename supports language '${language}'`, () => {
    const header = `attachment; filename="fallback.pptx"; filename*=UTF-8'${language}'%E6%8A%A5%E5%91%8A.pptx`
    assert.equal(responseFileName(header, 'resource://opaque-id'), '报告.pptx')
  })
}

test('extended filenames tolerate parameter whitespace and case', () => {
  assert.equal(responseFileName("inline; FILENAME* = utf-8'en'%E6%8A%A5%E5%91%8A.pdf  ", ''), '报告.pdf')
})

test('malformed extended filename retains the ordinary filename', () => {
  assert.equal(responseFileName("attachment; filename=report.pdf; filename*=UTF-8'en'%ZZ", ''), 'report.pdf')
})

test('extended filename still strips unsafe path components and control bytes', () => {
  assert.equal(responseFileName("attachment; filename*=UTF-8'en'..%2F..%2Freport%00.pdf", ''), 'report.pdf')
})

test('quoted download filenames preserve escaped quotes and semicolons', () => {
  assert.equal(responseFileName('attachment; filename="Q1 \\"draft\\"; final.pdf"', ''), 'Q1 "draft"; final.pdf')
})

test('source filename remains the fallback without a disposition', () => {
  assert.equal(responseFileName(null, 'local://1/exports/report.pdf'), 'report.pdf')
})

test('same-named attachments load only on request and retain their own bytes and MIME', async (t) => {
  const refs = [1, 2, 3, 4].map((i) => 'resource://' + String(i).repeat(22))
  const fetchMock = t.mock.method(globalThis, 'fetch', async (url: string) => {
    const target = new URL(url, 'https://weknora.example')
    assert.equal(target.pathname, '/api/v1/knowledge-bases/email-kb/files')
    const ref = target.searchParams.get('file_path') ?? ''
    const i = refs.indexOf(ref)
    if (i < 0) return new Response(null, { status: 403 })
    return new Response(new Uint8Array([i + 1]), {
      headers: {
        'Content-Disposition': 'attachment; filename=AttachedImage',
        'X-WeKnora-Preview-Mime': 'image/png',
      },
    })
  })
  const signal = new AbortController().signal
  assert.equal(fetchMock.mock.callCount(), 0)
  for (const i of [3, 1, 4, 2]) {
    const file = await loadDocumentAttachment(refs[i - 1]!, 'email-kb', signal)
    assert.equal(file.fileName, 'AttachedImage')
    assert.equal(file.blob.type, 'image/png')
    assert.deepEqual(new Uint8Array(await file.blob.arrayBuffer()), new Uint8Array([i]))
  }
  await assert.rejects(loadDocumentAttachment('resource://' + 'x'.repeat(22), 'email-kb', signal), /403/)
})
