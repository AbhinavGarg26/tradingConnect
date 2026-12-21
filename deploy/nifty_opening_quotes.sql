CREATE TABLE IF NOT EXISTS nifty_opening_quotes_15s (
    session_date date NOT NULL,
    bar_start timestamptz NOT NULL,
    instrument_token bigint NOT NULL,
    symbol text NOT NULL,
    side text NOT NULL CHECK (side IN ('CE','PE','SPOT')),
    expiry date, strike numeric, lot integer, opening_atm numeric NOT NULL,
    open numeric, high numeric, low numeric, close numeric,
    bid numeric, ask numeric, bid_qty bigint, ask_qty bigint,
    cumulative_volume bigint, oi bigint, last_trade timestamptz,
    first_quote timestamptz, last_quote timestamptz, received_at timestamptz,
    updates integer NOT NULL, dropped integer NOT NULL,
    quality text NOT NULL,
    PRIMARY KEY(session_date,bar_start,instrument_token)
);
