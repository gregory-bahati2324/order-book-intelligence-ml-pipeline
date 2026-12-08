import { clamp, fmtBps, fmtCompact, fmtDuration, fmtPct, fmtPrice, fmtQty, fmtSigned } from '@/utils/format'

describe('format', () => {
  it('formats prices and quantities with sensible precision', () => {
    expect(fmtPrice(100000.123, 1)).toBe('100,000.1')
    expect(fmtPrice(null)).toBe('—')
    expect(fmtPrice(NaN)).toBe('—')
    expect(fmtQty(0.0023)).toBe('0.0023')
    expect(fmtQty(2.5)).toBe('2.500')
    expect(fmtQty(25)).toBe('25.00')
    expect(fmtQty(1234.56)).toBe('1,234.6')
    expect(fmtQty(undefined)).toBe('—')
  })
  it('uses a true minus sign and never shows -0', () => {
    expect(fmtSigned(0.42)).toBe('+0.42')
    expect(fmtSigned(-0.42)).toBe('\u22120.42')
    expect(fmtSigned(-0.0001)).toBe('0.00')
    expect(fmtSigned(Infinity)).toBe('—')
  })
  it('formats percentages, basis points, compact numbers and durations', () => {
    expect(fmtPct(0.456)).toBe('46%')
    expect(fmtPct(0.4567, 1)).toBe('45.7%')
    expect(fmtBps(1.234)).toBe('1.23\u00a0bps')
    expect(fmtCompact(1_250_000)).toBe('1.25M')
    expect(fmtCompact(12.345)).toBe('12.35')
    expect(fmtDuration(5)).toBe('5s')
    expect(fmtDuration(125)).toBe('2m 5s')
    expect(fmtDuration(7500)).toBe('2h 5m')
    expect(fmtDuration(-1)).toBe('—')
  })
  it('clamps', () => {
    expect([clamp(5, 0, 3), clamp(-1, 0, 3), clamp(2, 0, 3)]).toEqual([3, 0, 2])
  })
})
