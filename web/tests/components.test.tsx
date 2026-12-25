import { it, expect, vi, afterEach } from 'vitest'
import { cleanup, render, screen, fireEvent, act } from '@testing-library/react'
import { Sample, replay } from '../src/sample/Sample'
import { Heading, Help } from '../src/features/customer/Tracking'
import { RequestError, type Schema } from '../src/api/client'
afterEach(() => {
  cleanup()
  vi.useRealTimers()
})
it('pauses every replay value, clears later steps on restart and hides location on signal loss', () => {
  vi.useFakeTimers()
  const { container } = render(<Sample />)
  const button = (name: string) => screen.getByRole('button', { name })
  const image = container.innerHTML
  act(() => vi.advanceTimersByTime(90000))
  expect(container.innerHTML).toEqual(image)
  fireEvent.click(button('Play'))
  act(() => vi.advanceTimersByTime(2000))
  fireEvent.click(button('Pause'))
  expect(screen.getByText('Location updated 8 seconds ago')).toBeTruthy()
  fireEvent.click(button('Show signal loss'))
  expect(container.querySelector('.scooter')).toBeNull()
  expect(container.querySelector('.arrival')).toBeNull()
  fireEvent.click(button('Restore signal'))
  expect(container.querySelector('.scooter')).toBeTruthy()
  fireEvent.click(button('Restart'))
  expect(screen.getByText('Waiting for payment')).toBeTruthy()
  expect(container.querySelectorAll('time')).toHaveLength(1)
})
it('discards support from earlier states and renders untrusted text literally', async () => {
  const reply: Schema['Answer'] = {
    status: 'PICKED_UP',
    eta_minutes: null,
    gps_stale: false,
    answer: '<b>test</b>',
    delay_code: 'UNKNOWN',
    delay_confirmed: false,
    at_risk: true,
  }
  const props = { ask: async () => reply, sample: false }
  const { rerender, container } = render(<Help {...props} revision="first" />)
  fireEvent.click(screen.getByText('Why is it late?'))
  expect(await screen.findByText('At risk of delay')).toBeTruthy()
  expect(screen.getByText(reply.answer)).toBeTruthy()
  expect(container.querySelector('b')).toBeNull()
  rerender(<Help {...props} revision="second" />)
  expect(screen.queryByText(reply.answer)).toBeNull()
})

it('respects the support retry time and clears the warning when the cooldown ends', async () => {
  vi.useFakeTimers()
  const ask = vi.fn(async () => {
    throw new RequestError(429, 'Too many requests.', Date.now() + 2000)
  })
  render(<Help sample={false} ask={ask} revision="1" />)
  const button = screen.getByText('Why is it late?') as HTMLButtonElement
  await act(async () => {
    fireEvent.click(button)
  })
  expect(button.disabled).toBe(true)
  expect(screen.getByRole('alert').textContent).toContain('2s')
  act(() => vi.advanceTimersByTime(1500))
  fireEvent.click(button)
  expect(ask).toHaveBeenCalledOnce()
  act(() => vi.advanceTimersByTime(500))
  expect(button.disabled).toBe(false)
  expect(screen.queryByRole('alert')).toBeNull()
})

it('explains a traffic adjustment only while its estimate is fresh', () => {
  const ticket = replay(30)
  const snapshot = { ...ticket.snapshot!, traffic_adjusted: true }
  const now = Date.parse(snapshot.location_received_at!) - ticket.offset
  const { rerender } = render(<Heading ticket={{ ...ticket, snapshot }} now={now} />)
  expect(screen.getByText('Slower nearby traffic')).toBeTruthy()
  rerender(<Heading ticket={{ ...ticket, snapshot }} now={now + 90000} />)
  expect(screen.queryByText('Slower nearby traffic')).toBeNull()
})
