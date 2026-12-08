/** Plain-language names for backend signal labels. */
export const LABEL_TEXT: Record<string, string> = {
  increasing_buying_pressure: 'Buying pressure rising',
  increasing_selling_pressure: 'Selling pressure rising',
  weakening_buying_pressure: 'Buying pressure fading',
  weakening_selling_pressure: 'Selling pressure fading',
  ask_absorption: 'Buying absorbed by sellers',
  bid_absorption: 'Selling absorbed by buyers',
  buy_sweep: 'Buy sweep through the book',
  sell_sweep: 'Sell sweep through the book',
  bid_addition_spike: 'Unusual bid additions',
  bid_withdrawal_spike: 'Unusual bid withdrawals',
  ask_addition_spike: 'Unusual ask additions',
  ask_withdrawal_spike: 'Unusual ask withdrawals',
  book_not_synced: 'Order book not synchronized',
  no_data: 'Not enough data yet',
}

export const GROUP_TEXT: Record<string, string> = {
  book_depth: 'Book depth',
  top_of_book: 'Top of book',
  order_flow: 'Order flow',
  trade_flow: 'Trade flow',
  momentum: 'Momentum',
}

export const HIDDEN_LABELS = new Set(['bullish', 'bearish', 'neutral', 'unavailable'])
