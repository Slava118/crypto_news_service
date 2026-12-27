# Essential Crypto News

A Python service that publishes short English-language crypto briefs to Telegram. It covers major network upgrades and outages, material security incidents, stablecoins, regulation, and institutional developments.

The [GitHub Actions publisher](https://github.com/Slava118/crypto_news_service/actions/workflows/news.yml) checks feeds at minute 57 of each hour. Scheduled runs publish stories that meet the significance and verification criteria. If Telegram's public preview is slow to show a post, the bot waits briefly and can defer the rest of the run. GitHub can delay or skip scheduled runs.

## Editorial rules

- Read recent RSS items from CoinDesk, Cointelegraph, Decrypt, and The Block. Gemini ranks stories and looks for independent confirmation of the same central fact.
- Require a score of at least 8/10, two different publishers, and supporting excerpts present in both feeds. Every brief links to both publishers.
- Skip rumors, routine price moves, sponsored stories, and trading advice. Compare each candidate with publication history by URL and overlapping headline and summary terms. A run with no qualifying story sends nothing.

## Sentiment and impact

Posts use the channel's five-position sentiment bar and a separate impact label. The internal 8/10 cutoff measures editorial importance. A neutral story can qualify.

| Bar | Sentiment | Meaning for the affected asset, protocol, or sector |
| --- | --- | --- |
| 🟥⬜⬜⬜⬜ | Strongly negative | Exceptionally severe harm or market decline |
| ⬜🟧⬜⬜⬜ | Negative | Clear adverse effect |
| ⬜⬜🟨⬜⬜ | Neutral | Mixed effects or no clear direction supported by the sources |
| ⬜⬜⬜🟩⬜ | Positive | Clear beneficial effect |
| ⬜⬜⬜⬜🟦 | Strongly positive | Exceptionally large, corroborated benefit |

**Market Mover · now** indicates a documented immediate market effect. **Long Game · months** marks structural developments. **Background** covers other relevant context. Posts include one or two topic tags. Exceptional price moves and flows can qualify when two sources support them. Numeric figures in the headline and summary must appear in both feed excerpts. Sentiment describes the reported development and provides no price forecast.

## Set up Telegram and GitHub

1. In Telegram, add a dedicated bot to the channel as an administrator with **Post messages** permission. Use a new channel or import its public history before publishing, as described below.
2. In GitHub **Settings → Secrets and variables → Actions**, add repository secrets `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (a public `@username` or numeric `-100…` channel ID), and `GEMINI_API_KEY`. The default model is `gemini-3.5-flash-lite`. You can set the optional `GEMINI_MODEL` Actions variable to another supported Gemini Flash model. Use a Gemini project without billing enabled if you want to stay on the free tier. [Gemini API pricing](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.5-flash-lite)
3. Keep the `publication-state` branch and allow the workflow token to push to it. Its root `history.json` starts empty for a new channel. For an existing public channel, run `python -m newsbot --import-history --history imported-history.json` locally with the Telegram variables set. Review the import and commit it to `publication-state` as `history.json`. Telegram public previews are used to detect unexpected posts. For private channels, use a new channel dedicated to this bot, since the Bot API cannot backfill or compare the channel's history.
4. In **Actions → Telegram news publisher → Run workflow**, leave **reviewed_sources** blank. The dry run checks Telegram bot permissions and evaluates live feeds. It logs candidates and links without sending messages or saving history.
5. After checking the dry run, set the Actions repository variable `PUBLISH_ENABLED` to `true` to enable scheduled sends. To try a reviewed candidate immediately, run the workflow with its two source URLs separated by a space in **reviewed_sources**. The story will be sent only if exactly that pair still qualifies. Set `PUBLISH_ENABLED` to `false` to pause sends.

## On-chain Exchange Intelligence

The module discovers venues from DefiLlama's public spot and perp rankings. It compares each venue's share of reported sector volume over the trailing 30 completed UTC days with the preceding 30. A qualifying move changes share by at least 5 percentage points, or by at least 50% relative with a current share of at least 2%. The latest seven completed days must move at least 0.25 percentage points in the same direction versus the previous week. Material entrants and moves of at least two places into or within the top five can also qualify.

Daily snapshots cover the top 20 venues in each market plus Hyperliquid, Lighter, Aster, edgeX, GRVT, GMX, Jupiter and dYdX. The snapshot keeps venue and sector volume, share, perp open interest, reported protocol and holder revenue, and token market cap, FDV and circulating supply where available. Revenue is recorded by protocol, and market estimates carry their quote timestamp. The live publisher keeps 14 snapshots in its current state file and retains prior daily commits on `publication-state`. [DefiLlama spot DEXs](https://defillama.com/dexs) · [DefiLlama perps](https://defillama.com/perps) · [CoinGecko market data](https://docs.coingecko.com/reference/coins-markets)

The volume gate checks the venue totals against the sector chart. Posts report how the venue and its peers moved and credit independent corroboration when supplied. Volume alone cannot identify organic growth or quantify the effect of incentives. The same venue, market and direction have a 30-day repeat-publication window. Quantitative events share the editorial score threshold and Telegram reservation flow.

### Verify and enable

- Run `python -m newsbot --exchange-dry-run` to check public data and see prequalified events without Gemini or Telegram credentials. In GitHub Actions, select **exchange_preview** and leave **reviewed_sources** blank to test the combined publisher in dry-run mode.
- Scheduled exchange checks are opt-in through the Actions variable `EXCHANGE_INTELLIGENCE_ENABLED=true`. The first enabled run each UTC day collects data. Later runs use that day's snapshot and can publish eligible stories that are still unsent.
- Set `EXCHANGE_THRESHOLDS` to a JSON object to override any default. Supported keys and defaults are `points=5`, `relative=50`, `minimum_share=2`, `weekly_points=0.25`, `rank_change=2`, `rank_ceiling=5`, `rank_points=1`, `unlock_deviation=10` and `unlock_supply_share=0.25`. The two unlock thresholds are percentages.

### Verified token and venue evidence

Set `EXCHANGE_EVIDENCE_FILE` to the path of a reviewed JSON file in the checkout. The module checks it daily. Each entry supplies a stable `id`, a DefiLlama `venue` slug, `kind`, an observation `date` in YYYY-MM-DD, and `sources` as two `[label, URL]` pairs from independent domains. Review both sources before adding a record. Links alone cannot establish that two sources are independent.

- For `unlock` records, provide `symbol`, `scheduled`, `actual` and `circulating_supply_before` in token units. Cite the published schedule and the observed release separately. A verified outcome is material if it differs from schedule by at least 10% or releases at least 0.25% of pre-event circulating supply. Optional `new_supply` and `buybacks` must cover the same verified period.
- For `emissions`, `burn`, `governance`, `product` and `regulatory` events, provide a sourced `title` and `summary` stating the verified change and its relevance. Supply `new_supply` and `buybacks` together if both are known for the same period. Enter standalone buybacks and changes to revenue allocation in the capital-return evidence file.
- Use `incentives` records with `market` and `active: true` to document active programs. Use `volume` records with `market` and `direction` (`gains` or `loses`) to supply explicit independent corroboration of that market's share trend.

Actual unlocks and burns require verified outcomes. The public snapshot sources cannot establish which scheduled tokens were released, how many were sold, or how much protocol revenue funded buybacks.

## Token Buybacks and Revenue Allocation

The scheduled publisher scans official governance feeds and general crypto headlines for buyback, allocation and treasury-burn candidates on every run. The priority watchlist includes AAVE, ENA, SKY, LINK, KMNO, MORPHO and the tracked exchange tokens. It resolves official records, checks quoted facts and verifies finalized execution before editorial scoring. Candidates lacking proof stay pending for up to seven UTC days. Proposals stay in discovery, and routine purchases under the same program produce no alert.

An optional `CAPITAL_RETURN_EVIDENCE_FILE` can supply missing source links or transaction details. Each record requires a token symbol, stable `program_id`, `kind` (`new_buyback`, `resumed_buyback`, `revenue_allocation` or `treasury_burn`), `stage` (`proposal`, `approved` or `executed`), `date` (UTC), `official_url`, a verbatim `official_quote` confirming the milestone, and a `funding_source` stated in the quote for buybacks and allocations. For a new token, supply its verified `official_domain` and optional `coingecko_id`. Keep the same program ID across milestones for a program. A treasury burn uses the finalized receipt, registered token and treasury addresses, and official one-time burn amount. A burn of previously repurchased holdings is recorded separately from new buyback spending.

- Use `paused_since` for a resumption, with the pause and resumption both stated in the decision record. Allocation changes require the previous and new percentages and the `recipient_label` in the official decision. The default materiality threshold is five percentage points, configurable through `CAPITAL_RETURN_MIN_POINTS`.
- Use `budget_usd` and `budget_period` only when the official decision states them. Buyback records also specify `disposition` as `retained`, `burned`, `burn_address` or, for an approved policy, `undisclosed`. Posts report the magnitude relative to market cap when a date-aligned quote is available. The ratio for a completed buyback values the tokens acquired at that quote.
- For execution, set `first_execution: true`, provide a record confirming initial execution, and specify `funding_symbol` and `execution` (chain, transaction ID, funding contract or mint, payer and payee). Buybacks also require `asset`, `buyer` and `asset_from`. The app checks finalized ERC-20 transfers on Ethereum, Arbitrum, Base or Optimism, or finalized SPL token flows on Solana. Add an `account_reference_url` on an official domain when it supplies the treasury and token addresses. Use `funding_coingecko_id` for an allocation transaction when its payment token can be valued from a same-date market quote.
- For verified `issuance` or actual `unlocks`, supply `comparison_start`, `comparison_end`, `comparison_period`, `supply_evidence_url` and `supply_quote` with the amounts and period. The publisher compares issuance with an execution when the comparison covers the same day. Treasury retention and burns are shown separately.

In the Telegram news publisher workflow, select **capital_return_preview** with **reviewed_sources** blank to test discovery and verification without sending. [EVM receipt data](https://ethereum.org/developers/docs/apis/json-rpc/#eth_gettransactionreceipt) · [Finalized Solana transactions](https://solana.com/docs/rpc/http/gettransaction)

## Blockchain Tokenomics Intelligence

The chain scan uses completed UTC days and has its own opt-in setting, `CHAIN_INTELLIGENCE_ENABLED=true`. It shares the publisher's editorial cutoff, deduplication and reservation-based Telegram delivery. The current state retains up to 65 chain snapshots, including source links and observation dates. The scan posts when a structural event qualifies.

- **SOL.** The daily snapshot uses Solana Observer for native-token REV, transaction fees, MEV tips, fee burns, supply, stake participation, and staking yield components. It allocates confirmed staking and voting issuance over UTC days from finalized epoch records. It shows the date of the latest complete yield or issuance measurement if the newest day is still incomplete. The finalized RPC provides circulating supply and inflation. A SIMD-0550 alert requires two mainnet RPCs to agree on the feature slot, its prerequisite, and the block timestamp. The alert describes the 15% to 30% taper change and the 1.5% floor. [Solana Observer methodology](https://solana-observer.com/methodology) · [Solana Foundation SIMD-0550](https://solana.com/upgrades/faster-sol-disinflation)
- **ETH L1.** Midnight supply observations provide daily net growth. The snapshot keeps the reported rolling consensus issuance estimate, staking participation and rewards separate from transaction fees. The finalized burn ledger splits EIP-1559 execution base-fee burns from blob-fee burns. Priority fees are tracked separately where available. Relay bids and priority fees can overlap, so the scan leaves ETH-wide MEV and combined Ethereum REV unavailable until it has a comparable, non-overlapping data source. [ultrasound.money](https://ultrasound.money) · [ethwatch issuance and burn methodology, CC BY 4.0](https://ethwatch.org/methodology/issuance/) · [Ethereum consensus issuance](https://ethereum.org/roadmap/merge/issuance/)
- **Ethereum L2s and other chains.** The scan follows DEX volume, USD-pegged stablecoin supply and DeFi TVL shares for Ethereum, tracked rollups, Solana, BNB Chain, Tron, Sui, Monad and up to four additional networks selected by TVL. For SOL and ETH it subtracts the identified chain adapter from DefiLlama's chain-level protocol revenue total to measure application revenue. For Ethereum L2s, it reports user fees, transactions, and separately the amount paid to L1 for settlement and data availability. L2 user fees and L1 rent describe different cash flows. L1 rent contains both burned amounts and proceeds to validators. [DefiLlama DEX rankings](https://defillama.com/dexs/chains) · [growthepie rent methodology](https://www.growthepie.com/fundamentals/rent-paid)

The default event thresholds are a 25% shift in 30-day REV, a five percentage point share shift, a 0.25 percentage point change in annualized net supply growth, or other material changes in burns, application revenue or L1 settlement payments. The rolling windows require 60 consecutive completed days and confirmation by the latest week and the most recent three completed days. Set `CHAIN_THRESHOLDS` to a JSON object to override `rev_pct`, `share_points`, `net_inflation_points`, `burn_pct`, `min_burn_supply_points`, `application_revenue_pct`, `minimum_revenue_usd`, `rent_pct`, `minimum_rent_eth`, `confirmation_days`, `unlock_deviation` or `unlock_supply_share`.

Use `CHAIN_EVIDENCE_FILE` for reviewed treasury, vesting, governance, and other one-off events. Use the same evidence format as for exchanges, with `venue` set to the chain slug and `confirmed: true` only after checking the effective block, transaction or applicable official record. Accepted kinds are `unlock`, `upgrade`, `fee_policy`, `treasury`, `emissions`, `burn` and `staking`. Unlock records require actual and scheduled outcomes with separate evidence. Two independently sourced links are required for these records. The finalized feature account is the activation source for SIMD-0550.

For a local no-send preview, install `requirements-chain.txt` and run `python -m newsbot --chain-dry-run`. On GitHub Actions, select **chain_preview** and leave **reviewed_sources** blank to test the combined publisher in dry-run mode. Select **exchange_preview** as well to include the exchange scan.

## Publication history and recovery

The publisher pushes a reservation to GitHub before making a single Telegram send attempt. On success it records Telegram's message ID and timestamp-derived publication day. An unresolved reservation blocks later sends because Telegram might have accepted a timed-out request.

If a reservation remains pending, inspect Telegram around its `reserved_at` timestamp. If the post exists, add its message ID and Moscow date to the saved title, summary, and URLs in `posts`, then set `pending` to `null` in the same commit. Clear a reservation for a missing post only after confirming that it was never sent. If the public preview contains unexpected posts, merge their records into history. Run a dry run after reconciling the branch.

## Local development

Use Python 3.13. Windows needs the time-zone data in `requirements.txt`.

```sh
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python -m newsbot --dry-run --history path/to/history.json
```

Tests run offline. A local dry run uses the same three environment variables as the workflow and a copy of the current publication history.
