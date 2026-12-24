import { render, screen } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'
import { StrategyLab } from './StrategyLab'

afterEach(() => vi.unstubAllGlobals())

it('shows the empty state and request errors', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'boom' }), { status: 500 })))
  render(<StrategyLab />)
  expect(screen.getByText(/pick one from history/)).toBeInTheDocument()
  expect((await screen.findAllByRole('alert'))[0]).toHaveTextContent('boom')
})
