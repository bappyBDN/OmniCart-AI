import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DataUpload } from './DataUpload'

afterEach(() => { cleanup(); vi.restoreAllMocks() })

const status = {
  counts: { products: 117, image_products: 17, policies: 50, edgecases: 24, knowledge_documents: 0, stored_vectors: 0 },
  dense_status: 'not_started', index: null, job: null, database_schema: 'omnicart',
  embedding: { enabled: true, provider: 'gradio', url: 'https://example.hf.space', model: 'service:BAAI/bge-m3@main:1024', configured: true },
  bundled_files: ['products.json', 'edgecase.json'],
}

function fakeFile(name, text) {
  return { name, size: text.length, text: () => Promise.resolve(text) }
}

describe('admin data upload', () => {
  it('shows live counts and validates dropped files before importing', async () => {
    const request = vi.fn(async (path, options) => {
      if (path === '/knowledge/data/status') return status
      if (options?.body?.dry_run) return { imported: false, files: [{ file: 'kurtis.csv', kind: 'products', label: 'Products', rows: 3 }, { file: 'bad.json', kind: 'x', label: '' }].slice(0, 1), errors: [{ file: 'bad.json', error: 'Invalid JSON: Expecting value' }] }
      return {}
    })
    render(<DataUpload request={request} notify={vi.fn()} />)
    expect(await screen.findByText('117')).toBeInTheDocument()
    expect(screen.getByText('Edge-case Q&A')).toBeInTheDocument()

    fireEvent.drop(screen.getByText('Drop files here').closest('.data-drop'), {
      dataTransfer: { files: [fakeFile('kurtis.csv', 'product_id,name\nK1,Kurti'), fakeFile('bad.json', '{')] },
    })
    expect(await screen.findByText('Invalid JSON: Expecting value')).toBeInTheDocument()
    expect(screen.getByText('Products')).toBeInTheDocument()
    // A file with errors blocks the whole upload.
    expect(screen.getByRole('button', { name: /Upload & embed 2 files/ })).toBeDisabled()

    fireEvent.click(screen.getByRole('button', { name: 'Remove bad.json' }))
    await waitFor(() => expect(request).toHaveBeenLastCalledWith('/knowledge/data/upload', expect.objectContaining({ body: expect.objectContaining({ dry_run: true, files: [expect.objectContaining({ name: 'kurtis.csv' })] }) })))
  })

  it('imports the bundled folder in one click and reports progress', async () => {
    let current = status
    const request = vi.fn(async path => {
      if (path === '/knowledge/data/status') return current
      if (path === '/knowledge/data/import-bundled') {
        current = { ...status, job: { job_id: 'j1', state: 'running', stage: 'Embedding chunks', done: 40, total: 160 } }
        return { imported: true, report: { products_created: 100, image_products: 17, edgecases: 24 }, job: current.job }
      }
      return {}
    })
    const notify = vi.fn()
    render(<DataUpload request={request} notify={notify} />)
    fireEvent.click(await screen.findByRole('button', { name: /Import & embed all/ }))
    expect(await screen.findByText('40/160 chunks')).toBeInTheDocument()
    expect(screen.getByRole('progressbar')).toHaveAttribute('aria-valuenow', '25')
    expect(screen.getByText('Products added')).toBeInTheDocument()
    expect(notify).toHaveBeenCalledWith('Bundled data imported. Embedding started.')
  })
})
