# Golden-small one-minute fixture

`bars.csv.gz` contains the three most recent complete shared sessions found for
RELIANCE and HDFCBANK: 2026-11-23, 2026-11-25 and 2026-11-26. Each stock/session
has the 375 one-minute bars from 09:15 through 15:29 Asia/Kolkata. Source files
also contained a 09:14 record; it is outside the configured session bounds and
was excluded. Values were copied without filling or repair. Shoonya fields were
renamed as follows: `into`/`inth`/`intl`/`intc` to OHLC, `intv` to
`interval_volume`, and `v` to `cumulative_volume`.

Source root:
`H:\Guru\Learning\StockGLPM\data\raw\shoonya\NSE\minute`

| Source file | SHA-256 |
| --- | --- |
| `RELIANCE-EQ/2026-11-26.json.gz` | `D84D68F1A9E6CD53578AC2AA18F9FF5220D46B3D87A7E315944EF344CC0DB290` |
| `RELIANCE-EQ/2026-11-25.json.gz` | `DB72D88C69AD453B2F7563AC80FA80A5D05087E57E24B5162A8F0E7079F25505` |
| `RELIANCE-EQ/2026-11-23.json.gz` | `6E88C19D6D3160BEB59DF73EB4E52895E2AD95123EAC9279B1AA4A002E2BF024` |
| `HDFCBANK-EQ/2026-11-26.json.gz` | `7059A16244C6AA5BBD00BCBE544385FB902FA99A3B8D424B4815B2AC8DAA2E17` |
| `HDFCBANK-EQ/2026-11-25.json.gz` | `DB25199B9F4F86B57F30C15773B3CCB8E74378F3E9AAD34A99289E75EF9E160F` |
| `HDFCBANK-EQ/2026-11-23.json.gz` | `D65951EADE1B439B17F3BF58268169DB9E639153F64683AEE8B7A40F9F948907` |
